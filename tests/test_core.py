"""Unit tests: no network, no keys."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.agent import CallAgent, _append_user
from app.agents import DEFAULT_VOICE, VOICES, AgentError, AgentStore, profile_from_start
from app.audio import ULAW_TO_LINEAR, SentenceStream, SilenceTrimmer, cut_words, linear_to_ulaw, split_sentences
from app.campaigns import CAMPAIGNS, FREE_ESTIMATE, FURNACE_TUNE_UP
from app.config import get_settings
from app.models import CallRecord, Lead
from app.prompts import build_system, opening_line, system_text
from app.scheduling import DemoSchedule, Slot
from app.servicetitan import planned_actions
from app.speech.stt import DeepgramSTT, listen_url
from app.storage import FileStorage, RedisRestStorage
from app.tools import TOOLS, ToolBox

TODAY = date(2026, 12, 9)  # a Wednesday
NOW = datetime(2026, 12, 9, 9, 0)  # 9 AM
LEAD = Lead(name="Alex Morgan", phone="(323) 555-0147", address="2450 Sunset Blvd, Los Angeles, CA 90026", source="Angi", request="New AC")


# ------------------------------------------------------------------------------ audio + text
def test_sentence_stream_waits_for_what_follows_a_full_stop() -> None:
    stream = SentenceStream()
    assert stream.feed("Perfect! Let me check what we") == ["Perfect!"]
    assert stream.feed(" have open.") == []  # a full stop at the very end: wait for what follows
    assert stream.feed(" Dr.") == ["Let me check what we have open."]
    assert stream.feed(" Smith lives at 45 Main St. in Burbank. Okay") == ["Dr. Smith lives at 45 Main St. in Burbank."]
    assert stream.flush() == ["Okay"]


def test_sentence_cleanup_drops_markup_and_stage_directions() -> None:
    assert split_sentences("*laughs* Sure thing! [pause] Great.") == ["Sure thing!", "Great."]
    assert split_sentences("It's 9 a.m. on Tuesday. Works?") == ["It's 9 a.m. on Tuesday.", "Works?"]


def test_mulaw_round_trip_and_silence_trimmer() -> None:
    for sample in (0, 1000, -1000, 12000, -30000):
        assert abs(ULAW_TO_LINEAR[linear_to_ulaw(sample)] - sample) <= max(64, abs(sample) // 16)
    trimmer = SilenceTrimmer(keep_leading_ms=0, keep_trailing_ms=0)
    assert trimmer.feed(b"\xff" * 400 + b"\x10\x20" + b"\xff" * 10) == b"\x10\x20"
    assert trimmer.feed(b"\x30") == b"\xff" * 10 + b"\x30"
    assert trimmer.finish() == b""


def test_cut_words() -> None:
    assert cut_words("one two three four", 0.5) == ("one two", "three four")
    assert cut_words("one two", 0.0) == ("", "one two")


# ------------------------------------------------------------------------------ schedule + tools
def make_toolbox(campaign=FREE_ESTIMATE) -> ToolBox:
    record = CallRecord(lead=LEAD, campaign=campaign.key)
    return ToolBox(record=record, schedule=DemoSchedule(NOW), campaign=campaign, service=campaign.service)


def test_schedule_offers_today_while_there_is_time_and_respects_windows() -> None:
    schedule = DemoSchedule(NOW)  # 9 AM: the 8-2 window has started, 2-6 is still bookable today
    assert schedule.is_open(Slot(TODAY, "afternoon")) or schedule._full(Slot(TODAY, "afternoon"))
    assert not schedule.is_open(Slot(TODAY, "morning"))
    late = DemoSchedule(datetime(2026, 12, 9, 13, 0))  # 1 PM: nothing left today
    assert all(slot.day > TODAY for slot in late.open_slots())
    slots = schedule.open_slots(window="afternoon")
    assert slots and all(s.window == "afternoon" and s.arrival == "2 PM to 6 PM" for s in slots)
    assert DemoSchedule.parse("2026-12-10-morning") == Slot(date(2026, 12, 10), "morning")
    assert DemoSchedule.parse("tomorrow") is None


def test_booking_flow_and_servicetitan_actions() -> None:
    box = make_toolbox()
    result, error = box.run("check_availability", {"window": "morning"})
    assert not error and result["open_windows"]
    slot_id = result["open_windows"][0]["slot_id"]
    result, error = box.run("book_appointment", {
        "slot_id": slot_id, "service_address": LEAD.address, "notes": "Replace AC and furnace",
        "homeowner": "homeowner", "system_age": "about 20 years", "equipment_location": "attic", "email": "",
    })
    assert not error and result["result"] == "booked"
    assert box.outcome["booking"]["details"] == {"homeowner": "homeowner", "system_age": "about 20 years", "equipment_location": "attic"}
    assert box.outcome["status"] == "booked" and box.outcome["booking"]["job_type"] == FREE_ESTIMATE.job_type
    # the same window can't be booked twice
    other = make_toolbox()
    other.schedule = box.schedule
    assert other.run("book_appointment", {"slot_id": slot_id, "service_address": "x"})[0]["result"] == "not_available"
    actions = planned_actions(box.record)
    assert any(a.startswith("Create job") for a in actions)
    assert any("System age: about 20 years" in a for a in actions)


def test_booking_needs_a_real_slot_and_an_address() -> None:
    box = make_toolbox()
    assert box.run("book_appointment", {"slot_id": "next tuesday", "service_address": "x"})[1] is True
    assert box.run("book_appointment", {"slot_id": "2026-12-10-morning", "service_address": ""})[1] is True
    assert box.outcome["status"] == "in_progress"


def test_do_not_call_wins_and_end_call_ends() -> None:
    box = make_toolbox()
    box.run("schedule_callback", {"when": "tomorrow afternoon", "date": "2026-12-10", "window": "afternoon"})
    assert box.outcome["status"] == "callback"
    box.run("record_outcome", {"outcome": "do_not_call", "reason": "asked"})
    assert box.outcome["status"] == "do_not_call" and box.outcome["do_not_call"] is True
    assert any("Do Not Call" in a for a in planned_actions(box.record))
    assert box.run("record_outcome", {"outcome": "made_up"})[1] is True
    voicemail = make_toolbox()
    voicemail.run("record_outcome", {"outcome": "left_voicemail"})
    assert voicemail.outcome["status"] == "left_voicemail" and any("voicemail" in a for a in planned_actions(voicemail.record))
    assert box.run("end_call", {})[0] == {"result": "ending"} and box.ending


def test_tools_are_well_formed() -> None:
    names = {tool["name"] for tool in TOOLS}
    assert names == {"check_availability", "book_appointment", "schedule_callback", "record_outcome", "end_call"}
    assert all(tool["input_schema"]["type"] == "object" for tool in TOOLS)


# ------------------------------------------------------------------------------ agents
async def test_agent_store_create_assign_and_take_turns(tmp_path: Path) -> None:
    storage = FileStorage(tmp_path)
    store = AgentStore(storage, default_name="Sarah", default_voice="aura-2-harmonia-en")
    assert [a.name for a in await store.list()] == ["Sarah"]
    mike = await store.create({"name": "Mike", "voice": "aura-2-arcas-en", "campaigns": ["furnace_tune_up"]})
    await store.create({"name": "Emily", "voice": "aura-2-luna-en", "campaigns": ["furnace_tune_up"]})
    # Sarah (the default) is on both campaigns, so three agents take turns on the furnace one
    picks = [(await store.pick_for("furnace_tune_up")).name for _ in range(3)]
    assert sorted(picks) == ["Emily", "Mike", "Sarah"]
    assert (await store.pick_for("free_estimate")).name == "Sarah"
    await store.update(mike.id, {"active": False, "name": "Michael"})
    updated = await store.get(mike.id)
    assert updated is not None and updated.name == "Michael" and not updated.active
    with pytest.raises(AgentError):
        await store.create({"name": "R2-D2!", "voice": "aura-2-arcas-en", "campaigns": []})
    with pytest.raises(AgentError):
        await store.create({"name": "Zed", "voice": "not-a-voice", "campaigns": []})
    # another instance reading the same storage sees the same agents
    again = AgentStore(storage, default_name="X", default_voice="aura-2-harmonia-en")
    assert {a.name for a in await again.list()} == {"Sarah", "Michael", "Emily"}
    # a start message's agent is used as sent when this instance doesn't know its id
    sent = profile_from_start({"id": "abc", "name": "Dana", "voice": "aura-2-phoebe-en"})
    assert sent is not None and sent.name == "Dana" and profile_from_start({"name": "x!", "voice": "?"}) is None


async def test_agents_saved_with_a_retired_voice_get_the_default(tmp_path: Path) -> None:
    storage = FileStorage(tmp_path)
    await storage.set_json("agents", [{"id": "old1", "name": "Sarah", "voice": "aura-2-thalia-en", "campaigns": [], "active": True}])
    store = AgentStore(storage, default_name="Emily", default_voice="aura-2-thalia-en")
    assert store.default_voice == DEFAULT_VOICE
    [sarah] = await store.list()
    assert sarah.voice == DEFAULT_VOICE
    renamed = await store.update("old1", {"name": "Emily"})
    assert renamed.voice == DEFAULT_VOICE and {v["label"] for v in VOICES} == {"Arcas", "Asteria", "Harmonia", "Luna", "Phoebe", "Theia"}


async def test_redis_storage_speaks_the_upstash_rest_protocol() -> None:
    db: dict[str, str] = {}
    lists: dict[str, list[str]] = {}

    def run(cmd: list[str]):
        op = cmd[0]
        if op == "SET":
            db[cmd[1]] = cmd[2]
            return "OK"
        if op == "GET":
            return db.get(cmd[1])
        if op == "MGET":
            return [db.get(k) for k in cmd[1:]]
        if op == "LPUSH":
            lists.setdefault(cmd[1], []).insert(0, cmd[2])
            return len(lists[cmd[1]])
        if op == "LTRIM":
            lists[cmd[1]] = lists.get(cmd[1], [])[int(cmd[2]) : int(cmd[3]) + 1]
            return "OK"
        if op == "LRANGE":
            return lists.get(cmd[1], [])[int(cmd[2]) : int(cmd[3]) + 1]
        raise AssertionError(op)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        body = json.loads(request.content)
        if request.url.path.endswith("/pipeline"):
            return httpx.Response(200, json=[{"result": run(c)} for c in body])
        return httpx.Response(200, json={"result": run(body)})

    store = RedisRestStorage("https://redis.example", "tok", transport=httpx.MockTransport(handler))
    await store.set_json("agents", [{"name": "Sarah"}])
    assert await store.get_json("agents") == [{"name": "Sarah"}]
    for call_id in ("aaaaaa01", "aaaaaa02"):
        await store.save_call({"id": call_id, "lead": {"name": "Alex"}})
    assert [c["id"] for c in await store.recent_calls(10)] == ["aaaaaa02", "aaaaaa01"]
    assert (await store.get_call("aaaaaa01"))["lead"]["name"] == "Alex"
    assert await store.get_call("../etc") is None


# ------------------------------------------------------------------------------ prompts
def test_prompt_has_the_agent_the_lead_the_rules_and_the_script() -> None:
    settings = get_settings()
    now = datetime(2026, 12, 9, 9, 5, tzinfo=ZoneInfo("America/Los_Angeles"))
    opening = opening_line(LEAD, "Emily", settings)
    assert opening == "Hi, am I speaking with Alex?"
    text = system_text(build_system(settings=settings, campaign=FURNACE_TUNE_UP, agent_name="Emily", lead=LEAD, now=now, opening=opening))
    assert "You are Emily" in text and "this is Emily with Flo Heating and Air" in text
    assert "(310) 933-9334" in text and "8 AM to 2 PM" in text
    assert "$39" in text and "$89" in text and "December 31st" in text
    assert "never deny it and never claim to be human" in text
    assert "9:05 AM" in text and "Thu Dec 10 (tomorrow) = 2026-12-10" in text
    assert "2450 Sunset Blvd" in text and "{" not in text.replace("{\"", "")


def test_opening_without_a_name() -> None:
    lead = Lead(name="No Name", phone="", address="", source="Networx")
    assert "Is this the homeowner?" in opening_line(lead, "Sarah", get_settings())


def test_every_campaign_guide_fills_in() -> None:
    settings = get_settings()
    now = datetime(2026, 12, 9, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    for campaign in CAMPAIGNS.values():
        text = system_text(build_system(settings=settings, campaign=campaign, agent_name="Sarah", lead=LEAD, now=now, opening="Hi"))
        for placeholder in ("{agent}", "{company}", "{promo}", "{regular}", "{promo_end}"):
            assert placeholder not in text


# ------------------------------------------------------------------------------ agent turns
def test_cut_off_turns_keep_the_history_honest() -> None:
    agent = CallAgent(client=None, model="m", system=[], toolbox=make_toolbox())  # type: ignore[arg-type]
    # nothing heard: the words are carried into the next turn
    agent._turn = {"words": "yes this is Alex", "content": "yes this is Alex", "done_before": 0}
    agent.abort_turn("")
    assert agent.carry == "yes this is Alex" and agent.history == []
    words, content = agent._compose("sorry go ahead")
    assert words == "yes this is Alex sorry go ahead"
    # something heard: kept as a cut-off reply
    agent._turn = {"words": words, "content": content, "done_before": 0}
    agent.abort_turn("Hey Alex, this is Sarah")
    assert agent.history[-1] == {"role": "assistant", "content": "Hey Alex, this is Sarah —"}
    assert agent.carry == "" and "cut in" in agent.notes[0]


def test_user_turn_joins_trailing_tool_results() -> None:
    messages = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "{}"}]}]
    _append_user(messages, "hello")
    assert len(messages) == 1 and messages[0]["content"][-1] == {"type": "text", "text": "hello"}


# ------------------------------------------------------------------------------ STT events
def test_deepgram_results_become_turns() -> None:
    stt = DeepgramSTT(api_key="k", keyterms=["Flo", "Alex"])
    assert "keyterm=Flo" in stt.url and "encoding=mulaw" in listen_url(model="nova-3")
    interim = {"type": "Results", "is_final": False, "channel": {"alternatives": [{"transcript": "yes this"}]}}
    events = stt.translate(interim)
    assert [e.type for e in events] == ["speech_started", "delta"]
    final = {"type": "Results", "is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Yes, this is Alex."}]}}
    events = stt.translate(final)
    assert [e.type for e in events] == ["speech_stopped", "completed"] and events[-1].text == "Yes, this is Alex."
