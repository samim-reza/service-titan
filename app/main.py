"""HTTP + websocket server for the lead-call agent and its demo page.

    WS   /media                the call: the first message (``start``) carries the lead, the campaign
                               and the agent, then audio flows both ways (Twilio media-stream shape)
    GET  /api/calls[/{id}]     recent calls / one call's transcript and outcome
    GET/POST/PATCH/DELETE /api/agents   the agent profiles (name, voice, assigned campaigns)
    GET  /api/voices/preview   hear a voice before assigning it

A call needs nothing from server memory before its websocket opens, so any instance can serve it
(Vercel runs several). With ``APP_PASSWORD`` set, every page, API call and call socket needs the
login cookie first.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import anthropic
from fastapi import FastAPI, Form, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import CallAgent
from app.agents import VOICE_IDS, VOICES, AgentError, AgentProfile, AgentStore, profile_from_start
from app.bridge import CallBridge, CallSession
from app.campaigns import CAMPAIGNS, get_campaign
from app.config import ROOT, get_settings
from app.models import LEAD_SOURCES, OUTCOMES, CallRecord, Lead
from app.prompts import build_system, campaign_label, campaign_service, opening_line
from app.scheduling import DemoSchedule
from app.speech.stt import DeepgramSTT
from app.speech.tts import DeepgramTTS, TTSError
from app.storage import make_storage
from app.tools import ToolBox

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("flo")

settings = get_settings()
storage = make_storage(data_dir=settings.data_dir, redis_url=settings.redis_url, redis_token=settings.redis_token, hosted=settings.hosted)
agents = AgentStore(storage, default_name=settings.agent_name, default_voice=settings.voice)
tts = DeepgramTTS(api_key=settings.deepgram_api_key, voice=settings.voice)
claude = anthropic.AsyncAnthropic(
    api_key=settings.anthropic_api_key or None,
    default_headers={"anthropic-workspace-id": settings.anthropic_workspace_id} if settings.anthropic_workspace_id else None,
    max_retries=1,
    timeout=anthropic.Timeout(30.0, connect=5.0),
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await tts.aclose()


app = FastAPI(title="Flo Heating & Air — lead call agent", lifespan=lifespan)

# ---------------------------------------------------------------------------------- password gate
COOKIE = "flo_session"
OPEN_PATHS = {"/login", "/health", "/static/style.css"}


def _session_token() -> str:
    return hmac.new(settings.app_password.encode(), b"flo-lead-agent-session", hashlib.sha256).hexdigest()


def _signed_in(cookies: dict[str, str]) -> bool:
    return not settings.app_password or hmac.compare_digest(cookies.get(COOKIE, ""), _session_token())


@app.middleware("http")
async def password_gate(request: Request, call_next: Any) -> Response:
    if request.url.path in OPEN_PATHS or _signed_in(request.cookies):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return Response(json.dumps({"detail": "Sign in first."}), status_code=401, media_type="application/json")
    return RedirectResponse("/login", status_code=303)


LOGIN_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in · Lead call agent</title><link rel="stylesheet" href="/static/style.css"><link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 32 32%22%3E%3Crect width=%2232%22 height=%2232%22 rx=%228%22 fill=%22%230f766e%22/%3E%3Ctext x=%2216%22 y=%2222%22 font-size=%2218%22 text-anchor=%22middle%22 fill=%22white%22 font-family=%22sans-serif%22 font-weight=%22700%22%3EF%3C/text%3E%3C/svg%3E"></head>
<body><main class="login"><form method="post" action="/login" class="panel">
<h2>Lead call agent</h2><p class="hint">Enter the password to open the demo.</p>
<label>Password <input type="password" name="password" autofocus required></label>{error}
<button class="primary" type="submit">Sign in</button></form></main></body></html>"""


@app.get("/login")
async def login_page() -> HTMLResponse:
    return HTMLResponse(LOGIN_PAGE.format(error=""))


@app.post("/login")
async def login(password: str = Form("")) -> Response:
    if not settings.app_password or hmac.compare_digest(password, settings.app_password):
        response = RedirectResponse("/", status_code=303)
        if settings.app_password:
            response.set_cookie(COOKIE, _session_token(), httponly=True, samesite="lax", secure=settings.hosted, max_age=60 * 60 * 24 * 30)
        return response
    await asyncio.sleep(1.0)  # slow down guessing
    return HTMLResponse(LOGIN_PAGE.format(error='<p class="form-error">That password is not right.</p>'), status_code=401)


# ---------------------------------------------------------------------------------- pages + config
@app.get("/")
async def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "missing_keys": settings.missing_keys(), "storage": storage.kind}


@app.get("/api/config")
async def config() -> dict[str, Any]:
    return {
        "company": settings.company_name,
        "campaigns": [{"key": c.key, "label": campaign_label(c, settings)} for c in CAMPAIGNS.values()],
        "lead_sources": list(LEAD_SOURCES),
        "voices": VOICES,
        "outcomes": OUTCOMES,
        "missing_keys": settings.missing_keys(),
        "model": settings.model,
        "storage_persistent": storage.persistent,
        "max_call_seconds": settings.max_call_seconds,
    }


# ---------------------------------------------------------------------------------- agents
class AgentIn(BaseModel):
    name: str | None = None
    voice: str | None = None
    campaigns: list[str] | None = None
    active: bool | None = None


@app.get("/api/agents")
async def list_agents() -> list[dict[str, Any]]:
    return [agent.to_dict() for agent in await agents.list()]


@app.post("/api/agents", status_code=201)
async def create_agent(data: AgentIn) -> dict[str, Any]:
    try:
        return (await agents.create(data.model_dump(exclude_none=True))).to_dict()
    except AgentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch("/api/agents/{agent_id}")
async def update_agent(agent_id: str, data: AgentIn) -> dict[str, Any]:
    try:
        return (await agents.update(agent_id, data.model_dump(exclude_none=True))).to_dict()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Agent not found") from exc
    except AgentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.delete("/api/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: str) -> Response:
    try:
        await agents.delete(agent_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Agent not found") from exc
    except AgentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(status_code=204)


@app.get("/api/voices/preview")
async def preview_voice(voice: str, name: str = "") -> Response:
    if voice not in VOICE_IDS:
        raise HTTPException(status_code=404, detail="Unknown voice")
    if not settings.deepgram_api_key:
        raise HTTPException(status_code=503, detail="DEEPGRAM_API_KEY is not set")
    first = re.sub(r"[^A-Za-z .'\-]", "", name)[:30].strip() or "Sarah"
    text = f"Hi, this is {first} calling from {settings.company_name}. How are you doing today?"
    try:
        audio = await tts.preview_wav(text, voice=voice)
    except TTSError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=audio, media_type="audio/wav")


# ---------------------------------------------------------------------------------- calls
def _keyterms(lead: Lead, agent_name: str) -> list[str]:
    street = re.findall(r"[A-Za-z]{4,}", lead.address)[:4]
    return [settings.company_name, "Flo", "HVAC", "furnace", "tune-up", "estimate", "air conditioning", agent_name, *lead.name.split()[:3], *street]


async def _choose_agent(start: dict[str, Any], campaign_key: str) -> AgentProfile:
    """The agent the page picked (by id, or as sent if this instance can't find it), else the assigned one."""
    wanted = start.get("agent") if isinstance(start.get("agent"), dict) else None
    if wanted and wanted.get("id"):
        found = await agents.get(str(wanted["id"]))
        if found is not None:
            return found
        sent = profile_from_start(wanted)
        if sent is not None:
            return sent
    return await agents.pick_for(campaign_key)


async def _session(start: dict[str, Any]) -> CallSession:
    campaign = get_campaign(str(start.get("campaign") or ""))
    profile = await _choose_agent(start, campaign.key)
    lead = Lead.from_dict(start.get("lead") if isinstance(start.get("lead"), dict) else {})
    now = datetime.now(ZoneInfo(settings.timezone))
    opening = opening_line(lead, profile.name, settings)
    record = CallRecord(lead=lead, campaign=campaign.key, agent={"id": profile.id, "name": profile.name, "voice": profile.voice})
    toolbox = ToolBox(record=record, schedule=DemoSchedule(now.date()), campaign=campaign, service=campaign_service(campaign, settings))
    system = build_system(settings=settings, campaign=campaign, agent_name=profile.name, lead=lead, now=now, opening=opening)
    return CallSession(
        settings=settings,
        record=record,
        agent=CallAgent(client=claude, model=settings.model, system=system, toolbox=toolbox),
        stt=DeepgramSTT(api_key=settings.deepgram_api_key, keyterms=_keyterms(lead, profile.name)),
        tts=tts,
        voice=profile.voice,
        opening=opening,
    )


@app.websocket("/media")
async def media(websocket: WebSocket) -> None:
    if not _signed_in(websocket.cookies):
        await websocket.close(code=1008)
        return
    await websocket.accept()

    async def refuse(message: str) -> None:
        await websocket.send_text(json.dumps({"event": "error", "message": message}))
        await websocket.close(code=1008)

    try:
        first = json.loads(await asyncio.wait_for(websocket.receive_text(), 10))
    except Exception:  # noqa: BLE001
        first = {}
    start = first.get("start") if first.get("event") == "start" else None
    if not isinstance(start, dict):
        await refuse("The call didn't start properly. Try again.")
        return
    missing = settings.missing_keys()
    if missing:
        await refuse(f"Set {', '.join(missing)} and restart the server.")
        return
    tts.prewarm()
    session = await _session(start)
    logger.info("call_started id=%s campaign=%s agent=%s", session.record.id, session.record.campaign, session.record.agent.get("name"))
    record = await CallBridge(websocket, session).run()
    try:
        await storage.save_call(record.to_dict())
    except Exception as exc:  # noqa: BLE001 — the call itself already happened
        logger.warning("save_call_failed id=%s: %s", record.id, exc)
    logger.info("call_ended id=%s reason=%s outcome=%s usage=%s", record.id, record.end_reason, record.outcome["status"], record.usage)


@app.get("/api/calls")
async def recent_calls(limit: int = 20) -> list[dict[str, Any]]:
    calls = await storage.recent_calls(max(1, min(limit, 100)))
    return [
        {
            "id": data.get("id"),
            "started_at": data.get("started_at"),
            "lead": (data.get("lead") or {}).get("name"),
            "agent": (data.get("agent") or {}).get("name"),
            "campaign": data.get("campaign"),
            "outcome": data.get("outcome_label"),
            "seconds": (data.get("usage") or {}).get("seconds"),
        }
        for data in calls
    ]


@app.get("/api/calls/{call_id}")
async def get_call(call_id: str) -> dict[str, Any]:
    found = await storage.get_call(call_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Call not found")
    found.setdefault("actions", [])
    return found


# Static files last: routes declared above take priority.
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

__all__ = ["app"]
