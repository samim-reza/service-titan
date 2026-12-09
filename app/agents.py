"""Agent profiles: the call agents you create, each with a name, a voice and the campaigns it's
assigned to. A call is placed by the agent you pick, or by one of the agents assigned to the
lead's campaign (taking turns). Kept in the call storage (files locally, Redis when hosted).
"""

from __future__ import annotations

import re
import secrets
from dataclasses import asdict, dataclass, field
from typing import Any

from app.campaigns import CAMPAIGNS
from app.storage import Storage

#: The Deepgram Aura-2 voices offered for agents.
VOICES: list[dict[str, str]] = [
    {"id": "aura-2-arcas-en", "label": "Arcas", "gender": "male", "accent": "American"},
    {"id": "aura-2-asteria-en", "label": "Asteria", "gender": "female", "accent": "American"},
    {"id": "aura-2-harmonia-en", "label": "Harmonia", "gender": "female", "accent": "American"},
    {"id": "aura-2-luna-en", "label": "Luna", "gender": "female", "accent": "American"},
    {"id": "aura-2-phoebe-en", "label": "Phoebe", "gender": "female", "accent": "American"},
    {"id": "aura-2-theia-en", "label": "Theia", "gender": "female", "accent": "Australian"},
]
VOICE_IDS = {voice["id"] for voice in VOICES}
DEFAULT_VOICE = "aura-2-harmonia-en"
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,29}$")


class AgentError(ValueError):
    pass


@dataclass
class AgentProfile:
    name: str
    voice: str
    campaigns: list[str]
    active: bool = True
    id: str = field(default_factory=lambda: secrets.token_hex(4))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean(data: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "name" in data or not partial:
        name = " ".join(str(data.get("name") or "").split())
        if not _NAME_RE.match(name):
            raise AgentError("Give the agent a first name (letters only, up to 30 characters).")
        out["name"] = name
    if "voice" in data or not partial:
        voice = str(data.get("voice") or "")
        if voice not in VOICE_IDS:
            raise AgentError("Pick one of the listed voices.")
        out["voice"] = voice
    if "campaigns" in data or not partial:
        campaigns = data.get("campaigns") or []
        if not isinstance(campaigns, list) or any(c not in CAMPAIGNS for c in campaigns):
            raise AgentError("Unknown campaign.")
        out["campaigns"] = list(dict.fromkeys(campaigns))
    if "active" in data:
        out["active"] = bool(data["active"])
    return out


class AgentStore:
    """Agent profiles in the call storage, read fresh on every request (any instance may serve it)."""

    KEY = "agents"

    def __init__(self, storage: Storage, *, default_name: str, default_voice: str) -> None:
        self.storage = storage
        self.default_name = default_name
        self.default_voice = default_voice if default_voice in VOICE_IDS else DEFAULT_VOICE
        self._turn: dict[str, int] = {}

    async def _load(self) -> dict[str, AgentProfile]:
        agents: dict[str, AgentProfile] = {}
        for item in await self.storage.get_json(self.KEY) or []:
            try:
                agent = AgentProfile(**{k: item[k] for k in ("id", "name", "voice", "campaigns", "active") if k in item})
            except (TypeError, KeyError):
                continue
            if agent.voice not in VOICE_IDS:
                agent.voice = self.default_voice  # a voice that is no longer offered
            agents[agent.id] = agent
        if not agents:
            agent = AgentProfile(name=self.default_name, voice=self.default_voice, campaigns=list(CAMPAIGNS))
            agents[agent.id] = agent
            await self._save(agents)
        return agents

    async def _save(self, agents: dict[str, AgentProfile]) -> None:
        await self.storage.set_json(self.KEY, [a.to_dict() for a in agents.values()])

    async def list(self) -> list[AgentProfile]:
        return list((await self._load()).values())

    async def get(self, agent_id: str) -> AgentProfile | None:
        return (await self._load()).get(agent_id)

    async def create(self, data: dict[str, Any]) -> AgentProfile:
        agents = await self._load()
        agent = AgentProfile(**_clean(data))
        agents[agent.id] = agent
        await self._save(agents)
        return agent

    async def update(self, agent_id: str, data: dict[str, Any]) -> AgentProfile:
        agents = await self._load()
        agent = agents.get(agent_id)
        if agent is None:
            raise KeyError(agent_id)
        for key, value in _clean(data, partial=True).items():
            setattr(agent, key, value)
        await self._save(agents)
        return agent

    async def delete(self, agent_id: str) -> None:
        agents = await self._load()
        if agent_id not in agents:
            raise KeyError(agent_id)
        if len(agents) == 1:
            raise AgentError("Keep at least one agent.")
        del agents[agent_id]
        await self._save(agents)

    async def pick_for(self, campaign: str) -> AgentProfile:
        """The next active agent assigned to ``campaign`` (taking turns); any active agent if none is."""
        agents = list((await self._load()).values())
        assigned = [a for a in agents if a.active and campaign in a.campaigns]
        pool = assigned or [a for a in agents if a.active] or agents
        turn = self._turn.get(campaign, 0)
        self._turn[campaign] = turn + 1
        return pool[turn % len(pool)]


def profile_from_start(data: Any) -> AgentProfile | None:
    """The agent described in a call's start message, if it is a valid one (name + voice)."""
    if not isinstance(data, dict):
        return None
    try:
        clean = _clean({"name": data.get("name"), "voice": data.get("voice"), "campaigns": []})
    except AgentError:
        return None
    return AgentProfile(id=str(data.get("id") or "")[:16] or secrets.token_hex(4), **clean)


__all__ = ["DEFAULT_VOICE", "VOICES", "VOICE_IDS", "AgentError", "AgentProfile", "AgentStore", "profile_from_start"]
