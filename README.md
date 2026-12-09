# Flo Heating & Air — lead call agent

An outbound voice agent for the leads that land in ServiceTitan **Communications → Bookings**
(Angi, Networx, Modernize, the website). It calls the lead, follows the campaign script, handles
objections, books an arrival window, schedules call-backs and honors do-not-call requests, then
shows what the outcome would write to ServiceTitan.

Built the way Callisa (BanglaBot) runs its calls, focused on this one job:

```
browser mic (or, later, the phone line) ── 8 kHz μ-law frames ──▶ Deepgram Nova-3 (streaming STT)
                                                                        │ caller turns
                                                                        ▼
                                              Claude Haiku 4.5 + tools (availability, booking,
                                              callback, outcome, end call), streamed sentence by sentence
                                                                        │
caller ◀── paced 20 ms frames, cut off the moment the caller talks ── Deepgram Aura-2 (TTS)
```

## Try it

```bash
cp .env.example .env      # add ANTHROPIC_API_KEY (+ ANTHROPIC_WORKSPACE_ID) and DEEPGRAM_API_KEY
./run.sh                  # http://localhost:8010
```

1. **Test call** tab: fill in the lead (you play this person), pick the campaign and the agent, press
   **Start call**. Chrome asks for the microphone; headphones give the cleanest test.
2. Answer like a customer would. Talk over the agent to interrupt it; go quiet and it checks you're
   still there.
3. The right panel shows the outcome and the ServiceTitan updates it would make. Every call is kept
   under **Recent calls** with its transcript.

Without a microphone: `uv run python -m scripts.simulate` (type your lines, real model) or, with the
server running, `uv run python -m scripts.e2e_call` (a Deepgram voice plays the lead over the real
audio path and prints the transcript and reply latency).

## Agents

The **Agents** tab creates as many agents as you need: each has a name, one of six Aura-2 voices (Arcas, Asteria, Harmonia, Luna, Phoebe, Theia)
(**Hear it** plays a sample) and the campaigns it's assigned to. A call uses the agent you pick, or
the agents assigned to the lead's campaign take turns.

## Campaigns

Written from the scripts in `demo-script/` (`app/campaigns.py`):

- **Free estimate**: schedule a free in-home estimate for a new system; covers not interested,
  not sure yet, busy, already got an estimate, better price elsewhere, talk to spouse, I'll call you.
- **Furnace tune-up**: the pre-winter $39 (regularly $89) offer, until `PROMO_END_DATE`.

## How the agent behaves

- Talks the way Flo's own team does on the phone, modeled on a sample of their recorded calls: "Hi Alex, this is
  Emily with Flo Heating and Air", straight to the reason, offers a time early (today or tomorrow, 8–2 or 2–6),
  then a few quick questions (homeowner, system age, what it's doing, where it is, warranty or out of pocket,
  email for the estimate), and explains the day like the office does (two-hour window from dispatch, the
  technician calls 30 minutes ahead and texts his name and photo). Leaves the team's style of voicemail.
  One or two sentences at a time, and it always hands the turn back.
- **Honest about being an AI.** It doesn't announce it, but if someone sincerely asks whether
  they're talking to a person or an AI, it says it's an AI assistant calling for Flo and offers a call
  from the team. It never claims to be human. California's bot-disclosure law (B&P Code §17941)
  covers bots used in sales calls, and the FCC treats AI voices as "artificial" under the TCPA.
- Resists attempts to pull it off track: won't reveal its instructions, play someone else or go off-topic.
- Never invents prices, availability or promises; only says "booked" after the booking tool succeeds.
- Honors do-not-call immediately; sends gas-smell or CO-alarm callers to 911 instead of scheduling.

## ServiceTitan

Not connected yet. `app/servicetitan.py` lists what each outcome will write (job with arrival
window, booking converted, follow-up date, do-not-call, lead dismissed with reason, notes), and
`app/scheduling.py` stands in for ServiceTitan capacity. Connecting means: new Bookings start calls,
`check_availability` reads capacity, and the tools write through the API.

## Hosting on Vercel

The app is a FastAPI function (`app/main.py`) with a WebSocket per call.

- Set the variables from `.env.example` in the Vercel project, and always set `APP_PASSWORD`:
  every call spends Anthropic and Deepgram credit.
- A Vercel Hobby function (and its WebSocket) lasts at most 300 s, so hosted calls wrap up politely
  at 280 s (`MAX_CALL_SECONDS`).
- Function instances come and go: connect **Storage → Upstash Redis** in Vercel (it sets
  `KV_REST_API_URL` / `KV_REST_API_TOKEN`) to keep agents and call history. Without it they live in
  `/tmp` and reset.

## Tests

```bash
uv run pytest -q
```
