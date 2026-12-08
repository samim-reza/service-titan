"""Arrival-window availability for the demo.

Until ServiceTitan is connected this is a stand-in schedule shaped like the office's real one (from
the team's calls): an 8 AM–2 PM or a 2–6 PM window, any day, today included while there's still time,
with a fixed pattern of full windows so the agent sometimes has to offer another option. Dispatch
later narrows the window to two hours. Booking a window takes it. When the API is connected,
``open_slots`` reads ServiceTitan's capacity for the business unit and job type, and ``book`` becomes
the job/booking create call.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

WINDOWS: dict[str, str] = {"morning": "8 AM to 2 PM", "afternoon": "2 PM to 6 PM"}
#: Hour each window starts (local time).
WINDOW_START: dict[str, int] = {"morning": 8, "afternoon": 14}
#: A same-day window is offered only if it starts at least this many hours from now.
SAME_DAY_LEAD_HOURS = 2
DAYS_AHEAD = 21


def ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def spoken_day(day: date, today: date) -> str:
    """"today, Wednesday, December 9th" / "tomorrow, Thursday, December 10th" / "Saturday, December 12th"."""
    label = f"{day:%A}, {day:%B} {ordinal(day.day)}"
    if day == today:
        return f"today, {label}"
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
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.today = now.date()
        self.booked: set[str] = set()

    @property
    def first_day(self) -> date:
        return self.today

    @property
    def last_day(self) -> date:
        return self.today + timedelta(days=DAYS_AHEAD)

    @staticmethod
    def _full(slot: Slot) -> bool:
        """A fixed pattern of windows that are already full (about one in five)."""
        return (slot.day.toordinal() * 7 + (0 if slot.window == "morning" else 3)) % 5 == 0

    def _too_soon(self, slot: Slot) -> bool:
        if slot.day != self.today:
            return False
        return WINDOW_START[slot.window] < self.now.hour + SAME_DAY_LEAD_HOURS

    def is_open(self, slot: Slot) -> bool:
        return (
            self.first_day <= slot.day <= self.last_day
            and not self._too_soon(slot)
            and not self._full(slot)
            and slot.id not in self.booked
        )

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
