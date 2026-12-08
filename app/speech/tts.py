"""Deepgram Aura-2 text-to-speech, streamed as μ-law 8 kHz with no container (ported from Callisa).

The first bytes arrive ~0.3 s after the request and the bridge plays them as they arrive. Deepgram
drops an idle connection after ~5 s, so :meth:`DeepgramTTS.prewarm` reopens it while the caller's
turn is still being understood. Fixed lines (the greeting, "are you still there?") are kept in a
small in-memory cache so they play instantly the next time.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator

import httpx

SPEAK_URL = "https://api.deepgram.com/v1/speak"
WARM_URL = "https://api.deepgram.com/"
FRESH_SECONDS = 3.0
CACHE_LINES = 64


class TTSError(RuntimeError):
    pass


class DeepgramTTS:
    def __init__(self, *, api_key: str, voice: str = "aura-2-thalia-en", timeout_seconds: float = 10.0, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.voice = voice
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=5.0),
            headers={"Authorization": f"Token {api_key}", "Content-Type": "application/json"},
            transport=transport,
        )
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._used_at = 0.0
        self._warming: asyncio.Task[None] | None = None
        self.chars = 0

    def prewarm(self) -> None:
        """Open a connection now unless one is fresh or already opening (never raises, never waits)."""
        if (self._warming is not None and not self._warming.done()) or time.monotonic() - self._used_at < FRESH_SECONDS:
            return
        self._warming = asyncio.ensure_future(self._warm())

    async def _warm(self) -> None:
        try:
            await self._client.head(WARM_URL, timeout=5.0)
        except Exception:  # noqa: BLE001 — an optimization only
            return
        self._used_at = time.monotonic()

    async def stream(self, text: str, *, voice: str | None = None, cache: bool = False) -> AsyncIterator[bytes]:
        """μ-law 8 kHz audio for ``text`` as it is synthesized."""
        voice = voice or self.voice
        key = (voice, text)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            yield cached
            return
        warming = self._warming
        if warming is not None and not warming.done():
            await asyncio.wait({warming}, timeout=2.0)
        params = {"model": voice, "encoding": "mulaw", "sample_rate": 8000, "container": "none"}
        collected = bytearray()
        self.chars += len(text)
        try:
            async with self._client.stream("POST", SPEAK_URL, params=params, json={"text": text}) as response:
                if response.status_code != 200:
                    detail = (await response.aread()).decode("utf-8", "replace")[:200]
                    raise TTSError(f"deepgram_tts_http_{response.status_code}: {detail}")
                async for chunk in response.aiter_bytes():
                    if chunk:
                        if cache:
                            collected += chunk
                        yield chunk
        except httpx.HTTPError as exc:
            raise TTSError(f"deepgram_tts_{type(exc).__name__}") from exc
        finally:
            self._used_at = time.monotonic()
        if cache and collected:
            self._cache[key] = bytes(collected)
            while len(self._cache) > CACHE_LINES:
                self._cache.popitem(last=False)

    async def render(self, text: str, *, voice: str | None = None) -> bytes:
        return b"".join([chunk async for chunk in self.stream(text, voice=voice)])

    async def preview_wav(self, text: str, *, voice: str) -> bytes:
        """A short WAV clip at full quality, for trying a voice in the agent editor."""
        key = (f"wav:{voice}", text)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        params = {"model": voice, "encoding": "linear16", "sample_rate": 24000, "container": "wav"}
        try:
            response = await self._client.post(SPEAK_URL, params=params, json={"text": text})
        except httpx.HTTPError as exc:
            raise TTSError(f"deepgram_tts_{type(exc).__name__}") from exc
        if response.status_code != 200:
            raise TTSError(f"deepgram_tts_http_{response.status_code}: {response.text[:200]}")
        self._cache[key] = response.content
        while len(self._cache) > CACHE_LINES:
            self._cache.popitem(last=False)
        return response.content

    async def aclose(self) -> None:
        await self._client.aclose()


__all__ = ["DeepgramTTS", "TTSError"]
