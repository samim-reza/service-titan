"""Talk to the agent in the terminal (real Claude model, no audio, nothing saved).

    uv run python -m scripts.simulate                          # type your lines
    uv run python -m scripts.simulate --campaign furnace_tune_up --agent Mike
    uv run python -m scripts.simulate --say "Yes, speaking" --say "Morning works"   # scripted
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic

from app.agent import CallAgent
from app.campaigns import get_campaign
from app.config import get_settings
from app.models import CallRecord, Lead
from app.prompts import build_system, campaign_service, opening_line
from app.scheduling import DemoSchedule
from app.servicetitan import planned_actions
from app.tools import ToolBox


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--campaign", default="free_estimate")
    parser.add_argument("--agent", default="Sarah")
    parser.add_argument("--name", default="Alex Morgan")
    parser.add_argument("--address", default="2450 Sunset Blvd, Los Angeles, CA 90026")
    parser.add_argument("--say", action="append", default=[], help="a caller line (repeat for a script)")
    args = parser.parse_args()

    settings = get_settings()
    campaign = get_campaign(args.campaign)
    lead = Lead(name=args.name, phone="(323) 555-0147", address=args.address, source="Angi", request="New AC and furnace")
    now = datetime.now(ZoneInfo(settings.timezone))
    opening = opening_line(lead, args.agent, settings)
    record = CallRecord(lead=lead, campaign=campaign.key)
    toolbox = ToolBox(record=record, schedule=DemoSchedule(now.date()), campaign=campaign, service=campaign_service(campaign, settings))
    client = anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key or None,
        default_headers={"anthropic-workspace-id": settings.anthropic_workspace_id} if settings.anthropic_workspace_id else None,
    )
    agent = CallAgent(
        client=client,
        model=settings.model,
        system=build_system(settings=settings, campaign=campaign, agent_name=args.agent, lead=lead, now=now, opening=opening),
        toolbox=toolbox,
    )
    print(f"{args.agent}: {opening}")
    script = list(args.say)
    while not agent.ending:
        if script:
            line = script.pop(0)
            print(f"you: {line}")
        elif args.say:
            break
        else:
            try:
                line = input("you: ").strip()
            except EOFError:
                break
            if not line:
                continue
        lines: list[str] = []
        done_before = len(toolbox.done)
        await agent.run_turn(line, say=lines.append)
        print(f"{args.agent}: {' '.join(lines)}")
        for action in toolbox.done[done_before:]:
            print(f"   [tool] {action}")
    print("\noutcome:", json.dumps(record.outcome, indent=2))
    print("ServiceTitan:", *planned_actions(record), sep="\n  - ")
    print("usage:", agent.usage)


if __name__ == "__main__":
    asyncio.run(main())
