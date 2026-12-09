"""Settings, read once from the environment (and the project's ``.env``)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str
    anthropic_workspace_id: str
    deepgram_api_key: str
    #: The model that runs the conversation.
    model: str
    #: The name the agent uses on calls, and its Deepgram Aura-2 voice.
    agent_name: str
    voice: str
    company_name: str
    company_phone: str
    service_area: str
    #: Where the offices are, said when someone asks where the company is.
    company_locations: str
    timezone: str
    #: Furnace tune-up offer.
    promo_price: str
    regular_price: str
    promo_end_date: str
    #: Quiet seconds before "are you still there?", and the longest a call may run.
    silence_reprompt_seconds: float
    max_call_seconds: int
    data_dir: Path
    #: Running on Vercel (instances are short-lived; calls must end before the 300 s function limit).
    hosted: bool
    #: Upstash Redis REST credentials (Vercel Storage), for agents and call history that last.
    redis_url: str
    redis_token: str
    #: When set, the page and the API ask for this password first.
    app_password: str

    def missing_keys(self) -> list[str]:
        return [name for name, value in (("ANTHROPIC_API_KEY", self.anthropic_api_key), ("DEEPGRAM_API_KEY", self.deepgram_api_key)) if not value]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    hosted = bool(_env("VERCEL"))
    return Settings(
        anthropic_api_key=_env("ANTHROPIC_API_KEY"),
        anthropic_workspace_id=_env("ANTHROPIC_WORKSPACE_ID"),
        deepgram_api_key=_env("DEEPGRAM_API_KEY"),
        model=_env("AGENT_MODEL", "claude-haiku-4-5"),
        # Not a name anyone on the team uses, so callers aren't routed to a real person by mistake.
        agent_name=_env("AGENT_NAME", "Emily"),
        voice=_env("AGENT_VOICE", "aura-2-harmonia-en"),
        company_name=_env("COMPANY_NAME", "Flo Heating & Air"),
        # The office line the team leaves on voicemails.
        company_phone=_env("COMPANY_PHONE", "(310) 933-9334"),
        service_area=_env("SERVICE_AREA", "Los Angeles and the surrounding areas"),
        company_locations=_env("COMPANY_LOCATIONS", "the Beverly Hills area, with offices in the San Fernando Valley and Simi Valley"),
        timezone=_env("COMPANY_TIMEZONE", "America/Los_Angeles"),
        promo_price=_env("PROMO_PRICE", "$39"),
        regular_price=_env("REGULAR_PRICE", "$89"),
        promo_end_date=_env("PROMO_END_DATE", "2026-12-31"),
        silence_reprompt_seconds=float(_env("SILENCE_REPROMPT_SECONDS", "8")),
        # A Vercel Hobby function (and its websocket) lives at most 300 s: wrap up before that.
        max_call_seconds=int(_env("MAX_CALL_SECONDS", "280" if hosted else "600")),
        data_dir=Path(_env("DATA_DIR", "/tmp/flo-data" if hosted else str(ROOT / "data"))),
        hosted=hosted,
        redis_url=_env("KV_REST_API_URL") or _env("UPSTASH_REDIS_REST_URL"),
        redis_token=_env("KV_REST_API_TOKEN") or _env("UPSTASH_REDIS_REST_TOKEN"),
        app_password=_env("APP_PASSWORD"),
    )


__all__ = ["ROOT", "Settings", "get_settings"]
