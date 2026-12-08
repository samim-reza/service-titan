"""Arrival-window availability for the demo.

Until ServiceTitan is connected this is a stand-in schedule: morning (8 AM–12 PM) and afternoon
(12 PM–4 PM) arrival windows seven days a week, starting tomorrow, with a fixed pattern of full
windows so the agent sometimes has to offer another option. Booking a window takes it.
When the API is connected, ``open_slots`` reads ServiceTitan's capacity for the business unit
and job type, and ``book`` becomes the job/booking create call.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

WINDOWS: dict[str, str] = {"morning": "8 AM to 12 PM", "afternoon": "12 PM to 4 PM"}
DAYS_AHEAD = 21


def ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def spoken_day(day: date, today: date) -> str:
    """"tomorrow, Thursday, December 10th" / "Saturday, December 12th"."""
    label = f"{day:%A}, {day:%B} {ordinal(day.day)}"
    return f"tomorrow, {label}" if day == today + timedelta(days=1) else label


@dataclass(frozen=True)
class Slot:
    day: date
    window: str

    @property
    def id(self) -> str:
        return f"{self.day.isoformat()}-{self.window}"

    @property
    def arrival(self) -> str:
        return WINDOWS[self.window]

    def describe(self, today: date) -> dict[str, str]:
        return {"slot_id": self.id, "day": spoken_day(self.day, today), "date": self.day.isoformat(), "arrival_window": self.arrival}


class DemoSchedule:
    def __init__(self, today: date) -> None:
        self.today = today
        self.booked: set[str] = set()

    @property
    def first_day(self) -> date:
        return self.today + timedelta(days=1)

    @property
    def last_day(self) -> date:
        return self.today + timedelta(days=DAYS_AHEAD)

    @staticmethod
    def _full(slot: Slot) -> bool:
        """A fixed pattern of windows that are already full (about one in five)."""
        return (slot.day.toordinal() * 7 + (0 if slot.window == "morning" else 3)) % 5 == 0

    def is_open(self, slot: Slot) -> bool:
        return self.first_day <= slot.day <= self.last_day and not self._full(slot) and slot.id not in self.booked

    def open_slots(self, day: date | None = None, window: str | None = None, limit: int = 3) -> list[Slot]:
        windows = [window] if window in WINDOWS else list(WINDOWS)
        current = max(day or self.first_day, self.first_day)
        found: list[Slot] = []
        while current <= self.last_day and len(found) < limit:
            for name in windows:
                slot = Slot(current, name)
                if self.is_open(slot):
                    found.append(slot)
                    if len(found) >= limit:
                        break
            current += timedelta(days=1)
        return found

    @staticmethod
    def parse(slot_id: str) -> Slot | None:
        text = str(slot_id or "").strip()
        day_text, _, window = text.rpartition("-")
        if window not in WINDOWS:
            return None
        try:
            return Slot(date.fromisoformat(day_text), window)
        except ValueError:
            return None

    def book(self, slot: Slot) -> bool:
        if not self.is_open(slot):
            return False
        self.booked.add(slot.id)
        return True


__all__ = ["DAYS_AHEAD", "WINDOWS", "DemoSchedule", "Slot", "ordinal", "spoken_day"]
