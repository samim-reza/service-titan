"""One live call: the media websocket ↔ Deepgram STT ↔ the agent ↔ Deepgram TTS.

The browser (and later a phone carrier) speaks the Twilio media-stream shape: ``start``, then
20 ms ``media`` frames of 8 kHz μ-law, ``mark`` echoes once audio has been heard, ``stop``.
The server sends ``media``, ``mark`` and ``clear`` (stop playing now), plus ``transcript``,
``caller_partial``, ``state``, ``outcome`` and ``hangup`` for the demo page.

Turn design (after Callisa's bridge):
* Speaking: every sentence is its own TTS request, started the moment the model finishes the
  sentence, and played in order as its audio arrives — paced in 20 ms frames at most 0.6 s ahead
  of real time, so a ``clear`` on barge-in stops the voice within half a second.
* Hearing: caller turns arrive as ``completed`` STT events, merged over a short window and held
  while Deepgram still hears words. A caller who talks over the agent (two or more words that
  aren't the agent's own echo) cuts it off; the greeting and the goodbye can't be cut off.
* Silence: after a quiet stretch the agent asks if they're still there (twice), then says goodbye.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from app.agent import AgentError, CallAgent
from app.audio import FRAME_BYTES, SAMPLE_RATE, SilenceTrimmer, cut_words
from app.config import Settings
from app.models import CallRecord
from app.servicetitan import planned_actions
from app.speech.stt import DeepgramSTT, STTEvent
from app.speech.tts import DeepgramTTS

logger = logging.getLogger("flo.bridge")

#: How far ahead of real time outbound audio may run.
PLAYOUT_LEAD_SECONDS = 0.6
#: Speech length estimate for a line still being synthesized (~0.065 s per character).
BYTES_PER_CHAR = 520
#: How long after a finished caller sentence before the agent starts answering. Short on purpose:
#: if the caller keeps talking, the reply that started is cancelled and their words are merged.
MERGE_SECONDS = 0.1
_WORD_RE = re.compile(r"[a-z0-9']+")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


@dataclass
class CallSession:
    """Everything one call needs, prepared by the HTTP request that started it."""

    settings: Settings
    record: CallRecord
    agent: CallAgent
    stt: DeepgramSTT
    tts: DeepgramTTS
    voice: str
    opening: str
    created_at: float = field(default_factory=time.monotonic)


class Line:
    """One sentence the agent says: its audio (arriving) and where it sits on the playout clock."""

    def __init__(self, line_id: int, text: str, *, protected: bool, kind: str) -> None:
        self.id = line_id
        self.text = text
        self.protected = protected
        self.kind = kind
        self.chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.synth: asyncio.Task[None] | None = None
        self.cancelled = False
        self.sent_bytes = 0
        self.t_start: float | None = None
        self.t_end: float | None = None
        self.entry: dict[str, Any] | None = None

    def heard_fraction(self, now: float) -> float:
        if self.t_start is None or now <= self.t_start:
            return 0.0
        if self.t_end is not None:
            return min(1.0, (now - self.t_start) / max(self.t_end - self.t_start, 0.02))
        length = max(self.sent_bytes, len(self.text) * BYTES_PER_CHAR) / SAMPLE_RATE
        return min(1.0, (now - self.t_start) / max(length, 0.02))


class CallBridge:
    def __init__(self, websocket: WebSocket, session: CallSession) -> None:
        self.ws = websocket
        self.s = session
        self.settings = session.settings
        self.record = session.record
        self.agent = session.agent
        self.stt = session.stt
        self.tts = session.tts
        self.finished = asyncio.Event()
        self.closed = False
        self.end_reason = ""
        self._send_lock = asyncio.Lock()
        self._ids = itertools.count(1)
        self.play_queue: asyncio.Queue[Line] = asyncio.Queue()
        self.current: Line | None = None
        self.lines: list[Line] = []
        self.turn_lines: list[Line] = []
        self.turn_task: asyncio.Task[None] | None = None
        self.respond_task: asyncio.Task[None] | None = None
        self.finish_task: asyncio.Task[None] | None = None
        self.pending = ""
        self.playout_end = 0.0
        now = time.monotonic()
        self.started = now
        self.last_caller_activity = now
        self.last_partial_at = 0.0
        self.quiet_since = now
        self.reprompts = 0
        self._ending = False
        self._turn_started_at = 0.0
        self.agent.toolbox.on_change = self._outcome_changed

    # ------------------------------------------------------------------ plumbing
    @property
    def ending(self) -> bool:
        return self._ending or self.agent.ending

    async def send(self, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        try:
            async with self._send_lock:
                await self.ws.send_text(json.dumps(payload))
        except Exception:  # noqa: BLE001 — the page went away
            self.finished.set()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        return asyncio.get_running_loop().create_task(coro)

    def _outcome_changed(self) -> None:
        self._spawn(self.send_outcome())

    async def send_outcome(self) -> None:
        await self.send({"event": "outcome", "outcome": self.record.outcome, "actions": planned_actions(self.record)})

    async def _state(self, state: str) -> None:
        await self.send({"event": "state", "state": state})

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> CallRecord:
        """Run the call (the page's ``start`` message was already read) until either side hangs up."""
        try:
            await self.stt.connect()
        except Exception as exc:  # noqa: BLE001
            logger.warning("stt_connect_failed: %s", exc)
            await self.send({"event": "error", "message": "Couldn't reach Deepgram speech recognition. Check DEEPGRAM_API_KEY."})
            await self._close_socket()
            self.end_reason = "stt_failed"
            return self._finalize()
        tasks = [self._spawn(self._receive_loop()), self._spawn(self._stt_loop()), self._spawn(self._speaker_loop()), self._spawn(self._watchdog())]
        await self.send({"event": "agent", "agent": self.record.agent})
        await self.send_outcome()
        self.say(self.s.opening, protected=True, kind="greeting", cache=True)
        try:
            await self.finished.wait()
        finally:
            for task in [*tasks, self.turn_task, self.respond_task, self.finish_task]:
                if task is not None and not task.done() and task is not asyncio.current_task():
                    task.cancel()
            for line in self.lines:
                if line.synth is not None and not line.synth.done():
                    line.synth.cancel()
            with contextlib.suppress(Exception):
                await self.stt.close()
            record = self._finalize()
            await self.send_outcome()
            await self.send({"event": "ended", "reason": self.end_reason, "call_id": record.id})
            await self._close_socket()
        return record

    def _finalize(self) -> CallRecord:
        record = self.record
        if record.outcome["status"] == "in_progress":
            heard_caller = any(entry["role"] == "caller" for entry in record.transcript)
            record.outcome["status"] = "no_outcome" if heard_caller else "no_answer"
        record.ended_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        record.end_reason = self.end_reason or "ended"
        record.usage = {
            "seconds": round(time.monotonic() - self.started, 1),
            "llm": dict(self.agent.usage),
            "stt_audio_seconds": self.stt.audio_seconds(),
            "tts_characters": sum(len(line.text) for line in self.lines if line.t_start is not None),
        }
        record.actions = planned_actions(record)
        return record

    async def _close_socket(self) -> None:
        self.closed = True
        with contextlib.suppress(Exception):
            await self.ws.close()

    async def _hangup(self, reason: str) -> None:
        self.end_reason = self.end_reason or reason
        await self.send({"event": "hangup", "reason": reason})
        self.finished.set()

    # ------------------------------------------------------------------ caller audio in
    async def _receive_loop(self) -> None:
        try:
            while True:
                try:
                    message = json.loads(await self.ws.receive_text())
                except ValueError:
                    continue
                event = message.get("event")
                if event == "media":
                    await self.stt.send_audio_b64(str((message.get("media") or {}).get("payload") or ""))
                elif event == "stop":
                    break
        except Exception:  # noqa: BLE001 — the page closed or the socket dropped
            pass
        self.end_reason = self.end_reason or "caller_hung_up"
        self.finished.set()

    async def _stt_loop(self) -> None:
        failures = 0
        while not self.finished.is_set():
            async for event in self.stt.events():
                self._on_stt(event)
            if self.finished.is_set():
                return
            failures += 1
            if failures > 3:
                await self.send({"event": "error", "message": "Speech recognition dropped."})
                await self._hangup("stt_dropped")
                return
            try:
                await self.stt.connect()
            except Exception:  # noqa: BLE001
                await asyncio.sleep(1.0)

    def _on_stt(self, event: STTEvent) -> None:
        now = time.monotonic()
        if event.type == "speech_started":
            self.last_caller_activity = now
        elif event.type == "delta":
            self.last_caller_activity = self.last_partial_at = now
            self._spawn(self.send({"event": "caller_partial", "text": event.text}))
            if self._should_cut_in(event.text):
                self._cut_in()
        elif event.type == "completed":
            # The utterance is over: only words heard after this mean they're still talking.
            self.last_caller_activity = now
            self.last_partial_at = 0.0
            self._on_caller_text(event.text)
        elif event.type == "error":
            logger.warning("stt_error: %s", event.text)

    # ------------------------------------------------------------------ caller turns
    def _audible(self) -> bool:
        return self.current is not None or not self.play_queue.empty() or time.monotonic() < self.playout_end

    def _turn_running(self) -> bool:
        return self.turn_task is not None and not self.turn_task.done()

    def _is_echo(self, text: str) -> bool:
        """The agent's own voice coming back through the caller's microphone."""
        words = _words(text)
        if not words:
            return True
        now = time.monotonic()
        recent: set[str] = set()
        for line in self.lines[-4:]:
            if line.t_start is not None and (line.t_end is None or now - line.t_end < 1.0):
                recent.update(_words(line.text))
        if not recent:
            return False
        overlap = sum(1 for word in words if word in recent) / len(words)
        return overlap >= 0.8 and (len(words) >= 3 or self._audible())

    def _should_cut_in(self, text: str) -> bool:
        if self.ending or len(_words(text)) < 2:
            return False
        current = self.current
        if current is not None and current.protected:
            return False
        if self._audible():
            return not self._is_echo(text)
        return self._turn_running()

    def _on_caller_text(self, text: str) -> None:
        text = " ".join(text.split())
        if not text or self._is_echo(text) and self._audible():
            return
        self.reprompts = 0
        entry = self.record.add_line("caller", text)
        self._spawn(self.send({"event": "transcript", "role": "caller", "text": entry["text"]}))
        if self.ending:
            return
        current = self.current
        talking_over_greeting = current is not None and current.protected and not self.ending
        if not talking_over_greeting and (self._audible() or self._turn_running()):
            self._cut_in()
        self.pending = f"{self.pending} {text}".strip()
        self._schedule_reply()

    def _schedule_reply(self) -> None:
        if self.respond_task is not None and not self.respond_task.done():
            self.respond_task.cancel()
        self.respond_task = self._spawn(self._reply_soon())

    async def _reply_soon(self) -> None:
        await asyncio.sleep(MERGE_SECONDS)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and time.monotonic() - self.last_partial_at < 0.4:
            await asyncio.sleep(0.1)  # they're still talking: wait for the rest of the sentence
        while self.current is not None and self.current.protected and not self.ending:
            await asyncio.sleep(0.05)  # let the greeting finish
        text, self.pending = self.pending, ""
        if not text or self.ending or self.finished.is_set():
            return
        self.turn_lines = []
        self.tts.prewarm()
        self._turn_started_at = time.monotonic()
        self.turn_task = self._spawn(self._turn(text))

    async def _turn(self, text: str) -> None:
        await self._state("thinking")
        spoken = 0
        try:
            spoken = await self.agent.run_turn(text, say=lambda sentence: self.say(sentence))
        except AgentError as exc:
            logger.warning("agent_error: %s", exc)
            self.say("Sorry, I didn't quite catch that. Could you say it one more time?")
            return
        if self.agent.ending:
            if spoken == 0:
                self.say("Thanks so much for your time. Have a great day!", protected=True, kind="goodbye")
            await self._finish_after_speaking("agent_ended")
        elif spoken == 0:
            self.say("Sorry, could you say that one more time?")

    def _cut_in(self) -> None:
        """The caller talked over the agent (or over its thinking): stop and listen."""
        running = self._turn_running()
        if running:
            assert self.turn_task is not None
            self.turn_task.cancel()
        heard, unheard = self._stop_playback()
        if running:
            self.agent.abort_turn(heard)
        elif unheard:
            self.agent.note_cut_off(unheard)
        self._spawn(self._state("listening"))

    # ------------------------------------------------------------------ speaking
    def say(self, text: str, *, protected: bool = False, kind: str = "reply", cache: bool = False) -> Line:
        line = Line(next(self._ids), text, protected=protected or self.ending, kind=kind)
        line.synth = self._spawn(self._synthesize(line, cache))
        self.lines.append(line)
        if kind == "reply":
            self.turn_lines.append(line)
        self.play_queue.put_nowait(line)
        return line

    async def _synthesize(self, line: Line, cache: bool) -> None:
        try:
            async for chunk in self.tts.stream(line.text, voice=self.s.voice, cache=cache):
                line.chunks.put_nowait(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a failed sentence is skipped, the call goes on
            logger.warning("tts_failed: %s", exc)
        finally:
            line.chunks.put_nowait(None)

    async def _speaker_loop(self) -> None:
        while True:
            line = await self.play_queue.get()
            if line.cancelled:
                continue
            self.current = line
            try:
                await self._play(line)
            finally:
                self.current = None
            if self.play_queue.empty() and not self._turn_running() and not self.ending:
                await self._state("listening")

    async def _play(self, line: Line) -> None:
        trimmer = SilenceTrimmer()
        pending = bytearray()
        while True:
            chunk = await line.chunks.get()
            if line.cancelled:
                return
            if chunk is None:
                break
            pending += trimmer.feed(chunk)
            if pending and line.t_start is None:
                await self._line_started(line)
            if not await self._send_frames(line, pending, final=False):
                return
        pending += trimmer.finish()
        if not pending and line.t_start is None:
            return  # the voice failed for this sentence
        if line.t_start is None:
            await self._line_started(line)
        if await self._send_frames(line, pending, final=True):
            line.t_end = self.playout_end
            await self.send({"event": "mark", "mark": {"name": f"line-{line.id}"}})

    async def _line_started(self, line: Line) -> None:
        line.t_start = max(time.monotonic(), self.playout_end)
        if self._turn_started_at and line.kind == "reply":
            logger.info("reply_audio_ms=%d call=%s", int((time.monotonic() - self._turn_started_at) * 1000), self.record.id)
            self._turn_started_at = 0.0
        line.entry = self.record.add_line("agent", line.text, line=line.id)
        await self.send({"event": "transcript", "role": "agent", "text": line.text, "line": line.id})
        await self._state("speaking")

    async def _send_frames(self, line: Line, pending: bytearray, *, final: bool) -> bool:
        while len(pending) >= FRAME_BYTES or (final and pending):
            if line.cancelled or self.closed:
                return False
            frame = bytes(pending[:FRAME_BYTES])
            del pending[:FRAME_BYTES]
            clock = max(time.monotonic(), self.playout_end)
            await self.send({"event": "media", "media": {"payload": base64.b64encode(frame).decode("ascii")}})
            line.sent_bytes += len(frame)
            self.playout_end = clock + len(frame) / SAMPLE_RATE
            ahead = self.playout_end - time.monotonic()
            if ahead > PLAYOUT_LEAD_SECONDS:
                await asyncio.sleep(ahead - PLAYOUT_LEAD_SECONDS)
        return True

    def _stop_playback(self) -> tuple[str, str]:
        """Cut the voice off now. Returns (what the caller heard of this turn, what they didn't)."""
        now = time.monotonic()
        was_audible = self._audible()
        heard: list[str] = []
        unheard: list[str] = []
        for line in self.turn_lines:
            if line.cancelled:
                continue
            fraction = line.heard_fraction(now)
            if fraction >= 1.0:
                heard.append(line.text)
                continue
            part, rest = cut_words(line.text, fraction)
            if part:
                heard.append(part)
            if rest:
                unheard.append(rest)
            self._cancel_line(line)
            if line.entry is not None:
                line.entry["text"] = f"{part} —" if part else "—"
                line.entry["cut_off"] = True
                self._spawn(self.send({"event": "transcript_update", "line": line.id, "text": line.entry["text"]}))
        while not self.play_queue.empty():
            self._cancel_line(self.play_queue.get_nowait())
        self.playout_end = now
        if was_audible:
            self._spawn(self.send({"event": "clear"}))
        return " ".join(heard).strip(), " ".join(unheard).strip()

    @staticmethod
    def _cancel_line(line: Line) -> None:
        line.cancelled = True
        line.chunks.put_nowait(None)  # wakes the speaker if it is waiting on this line
        if line.synth is not None and not line.synth.done():
            line.synth.cancel()

    async def _wait_quiet(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while self._audible() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def _finish_after_speaking(self, reason: str) -> None:
        self._ending = True
        await self._wait_quiet()
        await asyncio.sleep(0.5)
        await self._hangup(reason)

    # ------------------------------------------------------------------ silence + limits
    async def _watchdog(self) -> None:
        settings = self.settings
        while not self.finished.is_set():
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if self.ending:
                continue
            if now - self.started > settings.max_call_seconds:
                if self.turn_task is not None and not self.turn_task.done():
                    self.turn_task.cancel()
                self._stop_playback()
                self.say("I'm so sorry, I have to wrap up this call. Someone from our office will follow up with you. Take care!", protected=True, kind="goodbye")
                self._ending = True
                self.finish_task = self._spawn(self._finish_after_speaking("time_limit"))
                continue
            busy = (
                self._audible()
                or self._turn_running()
                or (self.respond_task is not None and not self.respond_task.done())
                or bool(self.pending)
                or now - self.last_partial_at < 1.0
            )
            if busy:
                self.quiet_since = now
                continue
            quiet_for = now - max(self.quiet_since, self.last_caller_activity, self.playout_end)
            if quiet_for < settings.silence_reprompt_seconds:
                continue
            self.reprompts += 1
            self.quiet_since = now
            if self.reprompts <= 2:
                line = "Hello? Are you still there?" if self.reprompts == 1 else "Sorry, can you hear me okay?"
                self.agent.note(f'The line went quiet for a while, so you said: "{line}"')
                self.say(line, kind="prompt", cache=True)
            else:
                if self.record.outcome["status"] == "in_progress":
                    self.record.outcome["status"] = "no_answer"
                self.say("It sounds like I've lost you. We'll try you again another time. Take care!", protected=True, kind="goodbye", cache=True)
                self._ending = True
                self.finish_task = self._spawn(self._finish_after_speaking("no_response"))


__all__ = ["CallBridge", "CallSession", "Line"]
