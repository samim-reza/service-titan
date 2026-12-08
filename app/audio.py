"""Audio and text helpers for the phone-style media stream (8 kHz G.711 μ-law, 20 ms frames).

Ported from Callisa (BanglaBot ``backend/app/voice/audio.py``): the μ-law table, the RMS gate,
the streaming silence trimmer and the sentence splitter that cuts a reply into TTS requests.
"""

from __future__ import annotations

import math
import re

SAMPLE_RATE = 8000
FRAME_BYTES = 160  # 20 ms of 8 kHz μ-law
FRAME_SECONDS = 0.02


def _ulaw_decode(byte: int) -> int:
    u = ~byte & 0xFF
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    sample = (((mantissa << 3) + 0x84) << exponent) - 0x84
    return -sample if sign else sample


ULAW_TO_LINEAR: list[int] = [_ulaw_decode(i) for i in range(256)]


def linear_to_ulaw(sample: int) -> int:
    """One 16-bit linear sample as a μ-law byte (tests and the audio test client)."""
    bias, clip = 0x84, 32635
    sign = 0x80 if sample < 0 else 0
    sample = min(abs(sample), clip) + bias
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not sample & mask:
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def ulaw_rms(data: bytes) -> int:
    """RMS of raw μ-law bytes as 16-bit linear amplitude."""
    if not data:
        return 0
    total = 0
    for byte in data:
        sample = ULAW_TO_LINEAR[byte]
        total += sample * sample
    return int(math.sqrt(total / len(data)))


#: μ-law byte values that decode to (near) digital silence.
_ULAW_SILENCE = frozenset({0xFF, 0x7F, 0xFE, 0x7E})
_SILENCE_BYTES = bytes(sorted(_ULAW_SILENCE))


class SilenceTrimmer:
    """Trims the silence pads a TTS provider puts around a clip, on audio that arrives in chunks:
    leading silence is dropped (keeping ``keep_leading_ms``), an inner silent run is held back until
    sound follows it, and at most ``keep_trailing_ms`` of the final silence is let through."""

    def __init__(self, *, keep_leading_ms: int = 40, keep_trailing_ms: int = 120) -> None:
        self._keep_lead = SAMPLE_RATE * keep_leading_ms // 1000
        self._keep_trail = SAMPLE_RATE * keep_trailing_ms // 1000
        self._started = False
        self._held = bytearray()

    def feed(self, chunk: bytes) -> bytes:
        body = chunk.strip(_SILENCE_BYTES)
        if not body:
            self._held += chunk
            return b""
        first = len(chunk) - len(chunk.lstrip(_SILENCE_BYTES))
        before = self._held + chunk[:first]
        if not self._started:
            before = before[max(0, len(before) - self._keep_lead):]
            self._started = True
        self._held = bytearray(chunk[first + len(body):])
        return bytes(before) + body

    def finish(self) -> bytes:
        held, self._held = self._held, bytearray()
        return bytes(held[: self._keep_trail])


# ---------------------------------------------------------------------------------- sentences
_BOUNDARY_RE = re.compile(r"[.?!]+[\"')\]]*\s+")
#: A full stop after one of these does not end a sentence ("Dr. Smith", "45 Main St. in Burbank").
_ABBREVIATIONS = frozenset({
    "dr", "mr", "mrs", "ms", "mx", "st", "prof", "jr", "sr", "vs", "etc", "approx", "dept", "inc", "ltd", "co", "ave", "blvd",
    "rd", "apt", "ste", "mt", "ft", "e.g", "i.e", "est", "tel", "ext", "ln", "ct", "dr", "pl", "hwy", "pkwy",
})
_MERIDIEM_RE = re.compile(r"\b[ap]\.m$", re.IGNORECASE)
_LAST_WORD_RE = re.compile(r"([A-Za-z][A-Za-z.']*)$")


def _ends_sentence(before: str, after: str) -> bool:
    """Is the punctuation that ends ``before`` the end of a sentence, given what comes ``after``?"""
    if not after:
        return True
    if not before.endswith("."):
        return True  # "?" and "!" always end one
    stem = before.rstrip(".\"')]")
    match = _LAST_WORD_RE.search(stem)
    word = match.group(1) if match else ""
    if _MERIDIEM_RE.search(stem):
        return after[:1].isupper()
    if word.lower() == "no":
        return not after[:1].isdigit()
    if word.lower() in _ABBREVIATIONS:
        return False
    if len(word) == 1 and word.isupper() and word != "I":
        return False
    return not after[:1].islower()


_MARKUP_RE = re.compile(r"\*+[^*]*\*+|\[[^\]]*\]|[#_`~>|]")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")


def clean_for_speech(text: str) -> str:
    """What the voice should read: no markdown, stage directions ("*laughs*", "[pause]") or emoji."""
    text = _EMOJI_RE.sub("", _MARKUP_RE.sub(" ", str(text or "")))
    return " ".join(text.split())


class SentenceStream:
    """Cuts streamed model text into sentences as soon as each one is known to be complete,
    so the first sentence is being synthesized while the model is still writing the rest."""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, text: str) -> list[str]:
        self._buffer += text
        out: list[str] = []
        start = 0
        for match in _BOUNDARY_RE.finditer(self._buffer):
            before = self._buffer[start:match.end()].rstrip()
            after = self._buffer[match.end():]
            if not after:
                break  # what follows decides ("Dr." vs. a sentence end): wait for it
            if _ends_sentence(before, after):
                sentence = clean_for_speech(before)
                if sentence:
                    out.append(sentence)
                start = match.end()
        self._buffer = self._buffer[start:]
        return out

    def flush(self) -> list[str]:
        sentence = clean_for_speech(self._buffer)
        self._buffer = ""
        return [sentence] if sentence else []


def split_sentences(text: str) -> list[str]:
    stream = SentenceStream()
    return stream.feed(text) + stream.flush()


def cut_words(text: str, fraction: float) -> tuple[str, str]:
    """``text`` split after roughly ``fraction`` of its words: (heard, not heard)."""
    words = text.split()
    keep = max(0, min(len(words), round(len(words) * max(0.0, min(1.0, fraction)))))
    return " ".join(words[:keep]), " ".join(words[keep:])


__all__ = [
    "FRAME_BYTES",
    "FRAME_SECONDS",
    "SAMPLE_RATE",
    "ULAW_TO_LINEAR",
    "SentenceStream",
    "SilenceTrimmer",
    "clean_for_speech",
    "cut_words",
    "linear_to_ulaw",
    "split_sentences",
    "ulaw_rms",
]
