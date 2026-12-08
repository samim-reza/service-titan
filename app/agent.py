"""The conversation brain for one call: Claude Haiku 4.5 with the call tools.

One caller turn is one ``run_turn``: the reply streams and each finished sentence goes to the
voice right away (``say``), so the caller hears the first sentence while the rest is still being
written. A text line before a tool call ("Let me check what we have open.") is spoken while the
tool runs. If the caller cuts in, the bridge cancels the turn and ``abort_turn`` keeps the history
honest: what the caller actually heard is kept, and words nobody answered are carried into the
next turn.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anthropic
from anthropic import AsyncAnthropic

from app.audio import SentenceStream
from app.tools import TOOLS, ToolBox

#: Model requests per caller turn (a reply, a tool result, the reply after it ...).
MAX_STEPS = 4
MAX_TOKENS = 1024


class AgentError(RuntimeError):
    """The model could not be reached for this turn."""


def _content_dicts(blocks: Any) -> list[dict[str, Any]]:
    """The assistant's content blocks as plain request dicts (text and tool calls only)."""
    out: list[dict[str, Any]] = []
    for block in blocks:
        if block.type == "text" and block.text.strip():
            out.append({"type": "text", "text": block.text})
        elif block.type == "tool_use":
            out.append({"type": "tool_use", "id": block.id, "name": block.name, "input": block.input if isinstance(block.input, dict) else {}})
    return out


def _append_user(messages: list[dict[str, Any]], text: str) -> None:
    """Add the caller's turn; it joins a trailing user message (tool results) instead of a second one in a row."""
    if messages and messages[-1]["role"] == "user":
        last = messages[-1]
        content = last["content"] if isinstance(last["content"], list) else [{"type": "text", "text": last["content"]}]
        messages[-1] = {"role": "user", "content": [*content, {"type": "text", "text": text}]}
    else:
        messages.append({"role": "user", "content": text})


class CallAgent:
    def __init__(self, *, client: AsyncAnthropic, model: str, system: list[dict[str, Any]], toolbox: ToolBox) -> None:
        self.client = client
        self.model = model
        self.system = system
        self.toolbox = toolbox
        self.history: list[dict[str, Any]] = []
        #: Caller words that never got an answer (a reply nobody heard was cut off).
        self.carry = ""
        #: Notes from the phone system for the next turn ("the caller cut in ...").
        self.notes: list[str] = []
        self._turn: dict[str, Any] | None = None
        self.usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    @property
    def ending(self) -> bool:
        return self.toolbox.ending

    def note(self, text: str) -> None:
        self.notes.append(text)

    def note_cut_off(self, unheard: str) -> None:
        self.notes.append(f'The caller cut in while you were talking, so they didn\'t hear: "{unheard}"')

    def _compose(self, caller_text: str) -> tuple[str, str]:
        words = " ".join(part for part in (self.carry, caller_text.strip()) if part)
        lines = [f"[{note}]" for note in self.notes]
        lines.append(words or "[no words]")
        return words, "\n".join(lines)

    async def run_turn(self, caller_text: str, say: Callable[[str], None]) -> int:
        """Answer one caller turn. Returns how many sentences were handed to ``say``."""
        words, content = self._compose(caller_text)
        messages = list(self.history)
        _append_user(messages, content)
        self._turn = {"words": words, "content": content, "done_before": len(self.toolbox.done)}
        spoken = 0

        def speak(sentence: str) -> None:
            nonlocal spoken
            spoken += 1
            say(sentence)

        for _ in range(MAX_STEPS):
            message = await self._request(messages, speak)
            assistant = _content_dicts(message.content)
            if message.stop_reason == "max_tokens":
                # A cut-off tool input parses as a valid partial object: never run it.
                assistant = [block for block in assistant if block["type"] == "text"]
            if not assistant:
                break
            messages.append({"role": "assistant", "content": assistant})
            tool_calls = [block for block in assistant if block["type"] == "tool_use"]
            if message.stop_reason != "tool_use" or not tool_calls:
                break
            results = []
            for call in tool_calls:
                result, is_error = self.toolbox.run(call["name"], call["input"])
                results.append({"type": "tool_result", "tool_use_id": call["id"], "content": json.dumps(result), "is_error": is_error})
            messages.append({"role": "user", "content": results})
            if self.toolbox.ending:
                break
        self.history = messages
        self.carry = ""
        self.notes = []
        self._turn = None
        return spoken

    async def _request(self, messages: list[dict[str, Any]], speak: Callable[[str], None]) -> Any:
        splitter = SentenceStream()
        for attempt in range(2):
            try:
                async with self.client.messages.stream(
                    model=self.model,
                    max_tokens=MAX_TOKENS,
                    system=self.system,
                    tools=TOOLS,
                    messages=messages,
                    cache_control={"type": "ephemeral"},
                ) as stream:
                    async for event in stream:
                        if event.type == "text":
                            for sentence in splitter.feed(event.text):
                                speak(sentence)
                    message = await stream.get_final_message()
            except ValueError:
                # A tool input the SDK could not parse at all (eager input streaming): ask again once.
                if attempt == 0:
                    splitter = SentenceStream()
                    continue
                raise AgentError("unparseable tool input") from None
            except anthropic.APIError as exc:
                raise AgentError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
            for sentence in splitter.flush():
                speak(sentence)
            self._count(message.usage)
            return message
        raise AgentError("no reply")

    def _count(self, usage: Any) -> None:
        self.usage["requests"] += 1
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            self.usage[key] += int(getattr(usage, key, 0) or 0)

    def abort_turn(self, heard: str) -> None:
        """The caller cut in and the bridge cancelled the running turn. ``heard`` is what they heard of it."""
        turn, self._turn = self._turn, None
        if turn is None:
            return
        done = self.toolbox.done[turn["done_before"]:]
        if heard:
            messages = list(self.history)
            _append_user(messages, turn["content"])
            messages.append({"role": "assistant", "content": heard.rstrip() + " —"})
            self.history = messages
            self.carry = ""
            self.notes = ["The caller cut in while you were talking; they heard you up to the dash."]
        else:
            # Nothing was heard: their words still need an answer, together with what they say next.
            self.carry = turn["words"]
        if done:
            self.notes.append("Already done before they cut in: " + "; ".join(done) + ".")


__all__ = ["AgentError", "CallAgent", "MAX_STEPS"]
