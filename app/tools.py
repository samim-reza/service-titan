"""The agent's tools and what they do to the call record.

Today they write to the call record and the demo schedule; once ServiceTitan is connected the
same calls read capacity and create the job, the follow-up and the do-not-call flag there.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from app.campaigns import Campaign
from app.models import CallRecord
from app.scheduling import WINDOWS, DemoSchedule, spoken_day

_OUTCOMES = ["not_interested", "do_not_call", "already_handled", "still_deciding", "will_call_back", "wrong_number", "asked_for_human", "left_voicemail"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "check_availability",
        "description": "Open arrival windows for a visit. Call it after they say morning or afternoon (and a day, if they named one). Returns up to three open windows; offer at most two.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD from the calendar if they named a day; leave out for the soonest days."},
                "window": {"type": "string", "enum": ["morning", "afternoon", "any"]},
            },
            "required": [],
        },
    },
    {
        "name": "book_appointment",
        "description": "Book the visit in a window from check_availability, after they picked it and confirmed the service address.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "The slot_id of the window they chose."},
                "service_address": {"type": "string", "description": "The address they confirmed for the visit."},
                "notes": {"type": "string", "description": "What the visit is for (e.g. replace AC and furnace) and anything else useful for the technician."},
                "homeowner": {"type": "string", "description": "Whether they own it: homeowner, landlord, tenant, property manager, commercial..."},
                "system_age": {"type": "string", "description": "About how old the current system is, in their words."},
                "current_issue": {"type": "string", "description": "What the system is doing, or that it works fine."},
                "equipment_location": {"type": "string", "description": "Where the units are: attic, roof, closet, garage, side yard..."},
                "payment": {"type": "string", "description": "Home warranty, out of pocket, or interested in financing."},
                "timeline": {"type": "string", "description": "How soon they want the work done."},
                "email": {"type": "string", "description": "Email for the estimate, if they gave one."},
            },
            "required": ["slot_id", "service_address"],
        },
    },
    {
        "name": "schedule_callback",
        "description": "Note that we should call them back (they're busy, want a follow-up after talking it over, or want a person from the team).",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "when": {"type": "string", "description": "When, in their words (\"tomorrow afternoon\")."},
                "date": {"type": "string", "description": "YYYY-MM-DD from the calendar, if known."},
                "window": {"type": "string", "enum": ["morning", "afternoon", "evening", "any"]},
                "reason": {"type": "string", "description": "Why, in a few words."},
            },
            "required": ["when"],
        },
    },
    {
        "name": "record_outcome",
        "description": "Record how the call ended when it isn't a booking or a callback. Call it before saying goodbye.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": _OUTCOMES},
                "reason": {"type": "string", "description": "Their reason, in a few words."},
                "notes": {"type": "string", "description": "Anything the office should know."},
            },
            "required": ["outcome"],
        },
    },
    {
        "name": "end_call",
        "description": "Hang up. Only after you've said goodbye in this same reply.",
        "eager_input_streaming": True,
        "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": []},
    },
]


#: What the team asks once a visit is set, kept with the booking for the technician.
DETAIL_FIELDS = ("homeowner", "system_age", "current_issue", "equipment_location", "payment", "timeline", "email")


class ToolInputError(ValueError):
    pass


def _text(args: dict[str, Any], key: str, limit: int = 300) -> str:
    value = args.get(key)
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def _date(args: dict[str, Any], key: str = "date") -> date | None:
    text = _text(args, key, 20)
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ToolInputError(f"{key} must be YYYY-MM-DD from the calendar") from exc


class ToolBox:
    def __init__(self, *, record: CallRecord, schedule: DemoSchedule, campaign: Campaign, service: str, on_change: Callable[[], None] = lambda: None) -> None:
        self.record = record
        self.schedule = schedule
        self.campaign = campaign
        self.service = service
        self.on_change = on_change
        self.ending = False
        #: What the tools did, in words (told to the model if the caller cuts it off mid-turn).
        self.done: list[str] = []

    @property
    def outcome(self) -> dict[str, Any]:
        return self.record.outcome

    def run(self, name: str, args: Any) -> tuple[dict[str, Any], bool]:
        """Run one tool. Returns (result, is_error)."""
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"error": f"unknown tool {name}"}, True
        if not isinstance(args, dict):
            return {"error": "tool input must be an object"}, True
        try:
            result = handler(args)
        except ToolInputError as exc:
            return {"error": str(exc)}, True
        self.on_change()
        return result, False

    # ------------------------------------------------------------------ tools
    def _tool_check_availability(self, args: dict[str, Any]) -> dict[str, Any]:
        day = _date(args)
        window = _text(args, "window", 12)
        window = window if window in WINDOWS else None
        note = ""
        if day is not None and day < self.schedule.first_day:
            note = "That day has passed; these are the next open windows."
            day = None
        slots = self.schedule.open_slots(day, window)
        if day is not None and (not slots or slots[0].day != day):
            note = f"Nothing open on {spoken_day(day, self.schedule.today)}" + (f" in the {window}" if window else "") + "; these are the closest."
        if not slots:
            return {"open_windows": [], "note": "Nothing open in the next three weeks; offer a callback from the office."}
        result: dict[str, Any] = {"open_windows": [slot.describe(self.schedule.today) for slot in slots]}
        if note:
            result["note"] = note
        return result

    def _tool_book_appointment(self, args: dict[str, Any]) -> dict[str, Any]:
        slot = self.schedule.parse(_text(args, "slot_id", 40))
        if slot is None:
            raise ToolInputError("slot_id must be one returned by check_availability")
        address = _text(args, "service_address", 160)
        if not address:
            raise ToolInputError("confirm the service address with them first")
        previous = self.outcome.get("booking")
        if previous and previous.get("slot_id") == slot.id:
            return {"result": "booked", "day": previous["day"], "arrival_window": previous["arrival_window"], "note": "already booked"}
        if not self.schedule.book(slot):
            alternatives = [s.describe(self.schedule.today) for s in self.schedule.open_slots(slot.day, slot.window)]
            return {"result": "not_available", "note": "That window was just taken; offer one of these.", "open_windows": alternatives}
        if previous:  # they changed their mind: the old window goes back
            self.schedule.booked.discard(previous.get("slot_id", ""))
        booking = {
            "slot_id": slot.id,
            "date": slot.day.isoformat(),
            "day": spoken_day(slot.day, self.schedule.today),
            "arrival_window": slot.arrival,
            "service": self.service,
            "job_type": self.campaign.job_type,
            "service_address": address,
            "notes": _text(args, "notes", 500),
            "details": {key: _text(args, key, 160) for key in DETAIL_FIELDS if _text(args, key, 160)},
        }
        self.outcome["booking"] = booking
        self.outcome["status"] = "booked"
        self.done.append(f"booked {booking['day']}, {booking['arrival_window']}")
        return {"result": "booked", "day": booking["day"], "arrival_window": slot.arrival}

    def _tool_schedule_callback(self, args: dict[str, Any]) -> dict[str, Any]:
        when = _text(args, "when", 80)
        if not when:
            raise ToolInputError("say when to call back")
        day = _date(args)
        window = _text(args, "window", 12)
        callback = {"when": when, "date": day.isoformat() if day else "", "window": window if window in ("morning", "afternoon", "evening") else "", "reason": _text(args, "reason", 160)}
        self.outcome["callback"] = callback
        if self.outcome["status"] in ("in_progress", "no_outcome", "still_deciding", "asked_for_human"):
            self.outcome["status"] = "callback"
        self.done.append(f"scheduled a callback for {when}")
        return {"result": "callback_scheduled", "when": when}

    def _tool_record_outcome(self, args: dict[str, Any]) -> dict[str, Any]:
        outcome = _text(args, "outcome", 30)
        if outcome not in _OUTCOMES:
            raise ToolInputError(f"outcome must be one of {', '.join(_OUTCOMES)}")
        reason = _text(args, "reason", 200)
        notes = _text(args, "notes", 500)
        if outcome == "do_not_call":
            self.outcome["do_not_call"] = True
            self.outcome["status"] = "do_not_call"
        elif self.outcome["status"] not in ("booked", "do_not_call") and not (self.outcome["status"] == "callback" and outcome in ("still_deciding", "asked_for_human")):
            self.outcome["status"] = outcome
        if reason:
            self.outcome["reason"] = reason
        if notes:
            self.outcome["notes"] = notes
        self.done.append(f"recorded the outcome as {outcome}")
        return {"result": "recorded"}

    def _tool_end_call(self, args: dict[str, Any]) -> dict[str, Any]:
        self.ending = True
        return {"result": "ending"}


__all__ = ["DETAIL_FIELDS", "TOOLS", "ToolBox", "ToolInputError"]
