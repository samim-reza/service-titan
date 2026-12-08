"""End-to-end audio test without a microphone: plays the lead's part over the real media socket.

The caller's lines are spoken by a Deepgram voice and streamed in real time as 20 ms μ-law frames
(silence in between), exactly like the browser does; the agent's audio comes back and the script
waits for it to finish before saying the next line. Prints the transcript, the latency from the end
of each caller line to the agent's first audio, and the outcome.

    uv run python -m scripts.e2e_call                      # server on http://127.0.0.1:8010
    uv run python -m scripts.e2e_call --line "Yes, this is Alex." --line "Morning works."
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import time

import httpx
import websockets

from app.config import get_settings
from app.speech.tts import DeepgramTTS

DEFAULT_LINES = [
    "Yes, this is Alex.",
    "I'm good, thanks.",
    "Both, the heating and the air conditioning.",
    "Morning works better for me.",
    "The first one sounds good.",
    "Yes, that's the right address.",
    "No, that's everything. Thank you!",
]
SILENCE = b"\xff" * 160


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8010")
    parser.add_argument("--campaign", default="free_estimate")
    parser.add_argument("--line", action="append", default=[])
    parser.add_argument("--caller-voice", default="aura-2-orion-en")
    parser.add_argument("--password", default="", help="the server's APP_PASSWORD, if it has one")
    args = parser.parse_args()
    lines = args.line or DEFAULT_LINES

    settings = get_settings()
    tts = DeepgramTTS(api_key=settings.deepgram_api_key, voice=args.caller_voice)
    audio = [await tts.render(line) for line in lines]
    await tts.aclose()

    start = {
        "lead": {"name": "Alex Morgan", "phone": "(323) 555-0147", "address": "2450 Sunset Blvd, Los Angeles, CA 90026", "source": "Angi", "request": "New AC and furnace"},
        "campaign": args.campaign,
        "agent": None,
    }
    ws_url = args.base.replace("http", "ws", 1) + "/media"
    headers = {}
    if args.password:
        async with httpx.AsyncClient(base_url=args.base, timeout=20) as http:
            response = await http.post("/login", data={"password": args.password})
            cookie = response.cookies.get("flo_session") or http.cookies.get("flo_session")
            if not cookie:
                raise SystemExit("Sign-in failed: wrong --password?")
            headers["Cookie"] = f"flo_session={cookie}"
    last_agent_audio = 0.0
    caller_done_at: float | None = None
    latencies: list[float] = []
    ended = asyncio.Event()
    outcome: dict = {}

    async with websockets.connect(ws_url, max_size=4_000_000, additional_headers=headers) as ws:
        await ws.send(json.dumps({"event": "start", "start": start}))

        async def receive() -> None:
            nonlocal last_agent_audio, caller_done_at, outcome
            async for raw in ws:
                message = json.loads(raw)
                event = message.get("event")
                if event == "media":
                    now = time.monotonic()
                    if caller_done_at is not None:
                        latencies.append(now - caller_done_at)
                        caller_done_at = None
                    last_agent_audio = now
                elif event == "agent":
                    print(f"call with {message['agent']['name']}")
                elif event == "transcript":
                    who = "AGENT" if message["role"] == "agent" else "  you"
                    print(f"{who}: {message['text']}")
                elif event == "transcript_update":
                    print(f"  (cut off) {message['text']}")
                elif event == "outcome":
                    outcome = message
                elif event in ("hangup", "ended"):
                    print(f"[{event}] {message.get('reason', '')}")
                    if event == "ended":
                        ended.set()
                elif event == "error":
                    print("[error]", message.get("message"))

        receiver = asyncio.create_task(receive())
        clock = time.monotonic()

        async def frame(payload: bytes) -> None:
            nonlocal clock
            await ws.send(json.dumps({"event": "media", "media": {"payload": base64.b64encode(payload).decode()}}))
            clock += 0.02
            await asyncio.sleep(max(0.0, clock - time.monotonic()))

        async def silence_until_agent_done(max_wait: float = 25.0) -> None:
            # wait for the agent to start talking, then for 1.2 s without agent audio
            start = time.monotonic()
            while time.monotonic() - start < max_wait and not ended.is_set():
                await frame(SILENCE)
                if last_agent_audio > start and time.monotonic() - last_agent_audio > 1.2:
                    return

        try:
            await silence_until_agent_done()
            for clip in audio:
                if ended.is_set():
                    break
                for offset in range(0, len(clip), 160):
                    await frame(clip[offset:offset + 160].ljust(160, b"\xff"))
                caller_done_at = time.monotonic()
                await silence_until_agent_done()
            deadline = time.monotonic() + 15
            while not ended.is_set() and time.monotonic() < deadline:
                await frame(SILENCE)
        finally:
            if not ended.is_set():
                await ws.send(json.dumps({"event": "stop"}))
            await asyncio.wait({receiver}, timeout=5)

    print("\noutcome:", json.dumps(outcome.get("outcome", {}), indent=2))
    print("ServiceTitan:", *outcome.get("actions", []), sep="\n  - ")
    if latencies:
        print("reply latency after caller stopped (s):", ", ".join(f"{x:.2f}" for x in latencies), f"| avg {sum(latencies) / len(latencies):.2f}")


if __name__ == "__main__":
    asyncio.run(main())
