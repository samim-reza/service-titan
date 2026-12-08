"""A light energy voice-activity detector on 20 ms μ-law frames (ported from Callisa).

Deepgram's own endpointing is slow while audio keeps flowing (the caller's silence streams too),
so this watches the same frames and tells the STT session to ``Finalize`` once the caller has been
quiet for ``end_silence_ms``: the reply then starts well under a second after they stop.
Adaptive noise floor (falls fast, rises slowly), a few voiced frames to start, and an
end-of-utterance silence long enough that a mid-sentence pause doesn't split the turn.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.audio import FRAME_BYTES, ulaw_rms

FRAME_MS = 20


@dataclass(slots=True)
class VADEvent:
    #: start | end | discard (speech too short to count)
    type: str


class EnergyVAD:
    def __init__(
        self,
        *,
        min_rms: int = 400,
        factor: float = 3.0,
        cap_rms: int = 3000,
        start_ms: int = 60,
        min_speech_ms: int = 200,
        end_silence_ms: int = 550,
        max_utterance_ms: int = 30_000,
        floor_rise: float = 0.01,
        floor_rise_in_speech: float = 0.002,
        floor_fall: float = 0.12,
    ) -> None:
        self.min_rms = min_rms
        self.factor = factor
        self.cap_rms = cap_rms
        self.start_frames = max(1, start_ms // FRAME_MS)
        self.min_speech_frames = max(1, min_speech_ms // FRAME_MS)
        self.end_silence_frames = max(1, end_silence_ms // FRAME_MS)
        self.max_frames = max(1, max_utterance_ms // FRAME_MS)
        self.floor = 150.0
        self.floor_rise = floor_rise
        self.floor_rise_in_speech = floor_rise_in_speech
        self.floor_fall = floor_fall
        self._remainder = b""
        self.reset()

    def reset(self) -> None:
        self.in_speech = False
        self._onset = 0
        self._frames = 0
        self._voiced = 0
        self._silence_run = 0

    @property
    def threshold(self) -> int:
        return int(max(self.min_rms, min(max(self.cap_rms, self.min_rms), self.floor * self.factor)))

    def push(self, ulaw: bytes) -> list[VADEvent]:
        """Feed μ-law audio (any length); returns the events it completed."""
        data = self._remainder + ulaw
        whole = len(data) - len(data) % FRAME_BYTES
        self._remainder = data[whole:]
        events: list[VADEvent] = []
        for offset in range(0, whole, FRAME_BYTES):
            event = self._frame(data[offset : offset + FRAME_BYTES])
            if event is not None:
                events.append(event)
        return events

    def _frame(self, frame: bytes) -> VADEvent | None:
        rms = ulaw_rms(frame)
        voiced = rms >= self.threshold
        rise = self.floor_rise_in_speech if self.in_speech else self.floor_rise
        self.floor += (rms - self.floor) * (rise if rms > self.floor else self.floor_fall)
        if not self.in_speech:
            self._onset = self._onset + 1 if voiced else 0
            if self._onset < self.start_frames:
                return None
            self.in_speech = True
            self._frames = self._voiced = self._onset
            self._silence_run = 0
            return VADEvent("start")
        self._frames += 1
        if voiced:
            self._voiced += 1
            self._silence_run = 0
        else:
            self._silence_run += 1
        if self._silence_run < self.end_silence_frames and self._frames < self.max_frames:
            return None
        enough = self._voiced >= self.min_speech_frames
        self.reset()
        return VADEvent("end" if enough else "discard")


__all__ = ["EnergyVAD", "VADEvent"]
