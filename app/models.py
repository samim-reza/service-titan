"""The lead being called and the record of one call (transcript + outcome)."""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

LEAD_SOURCES = ("Angi", "Networx", "Modernize", "Website", "Google", "Previous customer", "Other")


def _clip(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


@dataclass
class Lead:
    name: str
    phone: str
    address: str
    source: str
    request: str = ""

    @property
    def first_name(self) -> str:
        first = self.name.split()[0] if self.name.split() else ""
        return "" if first.lower() in {"no", "unknown", "n/a", "customer"} else first

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Lead:
        return cls(
            name=_clip(data.get("name"), 80),
            phone=_clip(data.get("phone"), 30),
            address=_clip(data.get("address"), 160),
            source=_clip(data.get("source"), 40) or "Website",
            request=_clip(data.get("request"), 300),
        )


#: How a call can end up, as written to the lead.
OUTCOMES = {
    "in_progress": "Call in progress",
    "booked": "Appointment booked",
    "callback": "Call back later",
    "not_interested": "Not interested",
    "do_not_call": "Do not call",
    "already_handled": "Already taken care of",
    "still_deciding": "Still deciding",
    "will_call_back": "Will call us back",
    "wrong_number": "Wrong number / not the lead",
    "asked_for_human": "Wants a call from the team",
    "left_voicemail": "Left a voicemail",
    "no_answer": "No answer / call dropped",
    "no_outcome": "Ended without an outcome",
}


def new_outcome() -> dict[str, Any]:
    return {"status": "in_progress", "booking": None, "callback": None, "do_not_call": False, "reason": "", "notes": ""}


@dataclass
class CallRecord:
    lead: Lead
    campaign: str
    #: The agent profile that placed the call: id, name, voice.
    agent: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: secrets.token_hex(6))
    started_at: str = field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
    ended_at: str = ""
    end_reason: str = ""
    transcript: list[dict[str, Any]] = field(default_factory=list)
    outcome: dict[str, Any] = field(default_factory=new_outcome)
    usage: dict[str, Any] = field(default_factory=dict)
    #: What the outcome would write to ServiceTitan (filled in when the call ends).
    actions: list[str] = field(default_factory=list)

    def add_line(self, role: str, text: str, **extra: Any) -> dict[str, Any]:
        entry = {"role": role, "text": text, "at": datetime.now().astimezone().isoformat(timespec="seconds"), **extra}
        self.transcript.append(entry)
        return entry

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["outcome_label"] = OUTCOMES.get(self.outcome.get("status", ""), self.outcome.get("status", ""))
        return data



__all__ = ["LEAD_SOURCES", "OUTCOMES", "CallRecord", "Lead", "new_outcome"]
