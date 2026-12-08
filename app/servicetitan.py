"""What a call's outcome would write to ServiceTitan.

Nothing is sent yet: this lists, in plain words, the updates the ServiceTitan connection will make
for the outcome, so a test call shows exactly what would land in the account. When the API is
connected, each line becomes a call (CRM booking/lead update, JPM job create, customer
do-not-call, follow-up task).
"""

from __future__ import annotations

from app.models import CallRecord


def planned_actions(record: CallRecord) -> list[str]:
    lead = record.lead
    outcome = record.outcome
    status = outcome.get("status", "in_progress")
    who = lead.name or "the lead"
    actions: list[str] = []
    booking = outcome.get("booking")
    if booking:
        actions.append(
            f"Create job ({booking.get('job_type')}) for {who} at {booking.get('service_address')}: "
            f"{booking.get('day')}, arrival window {booking.get('arrival_window')}."
        )
        actions.append(f"Mark the lead's booking (from {lead.source}) as converted.")
        labels = {"homeowner": "Owner", "system_age": "System age", "current_issue": "Issue", "equipment_location": "Equipment",
                  "payment": "Payment", "timeline": "Timeline", "email": "Estimate email"}
        details = "; ".join(f"{labels.get(k, k)}: {v}" for k, v in (booking.get("details") or {}).items())
        summary = " ".join(part for part in (booking.get("notes", ""), f"({details})" if details else "") if part)
        if summary:
            actions.append(f"Job summary: {summary}")
    callback = outcome.get("callback")
    if callback:
        when = callback.get("when", "")
        day = f" ({callback['date']}{', ' + callback['window'] if callback.get('window') else ''})" if callback.get("date") else ""
        actions.append(f"Set a follow-up on the lead: call back {when}{day}.")
    if outcome.get("do_not_call"):
        actions.append(f"Mark {who} Do Not Call and suppress {lead.phone or 'the number'} from marketing calls.")
        actions.append("Dismiss the lead (reason: asked not to be called).")
    elif status == "not_interested":
        actions.append("Dismiss the lead (reason: not interested).")
    elif status == "already_handled":
        actions.append("Dismiss the lead (reason: already taken care of / went with another company).")
    elif status in ("still_deciding", "will_call_back"):
        actions.append("Keep the lead open with a note; no booking yet.")
    elif status == "wrong_number":
        actions.append(f"Flag {lead.phone or 'the number'} as a wrong number on the lead.")
    elif status == "asked_for_human" and not callback:
        actions.append("Create a task for the office to call them back.")
    elif status == "left_voicemail":
        actions.append("Log the voicemail on the lead and keep it in the call queue to try again.")
    elif status in ("no_answer", "no_outcome"):
        actions.append("Leave the lead in the call queue to try again.")
    note = " ".join(part for part in (outcome.get("reason", ""), outcome.get("notes", "")) if part)
    if note:
        actions.append(f"Add a note to the lead: {note}")
    return actions


__all__ = ["planned_actions"]
