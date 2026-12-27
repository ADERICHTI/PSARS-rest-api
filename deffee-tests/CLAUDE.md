> Backup copy of the `deffee` project's tests and notes (2026-12-28). The engine they test is `../deffee/`.
> Run from PSARS-rest-api: `python deffee-tests/run_tests.py` and `python deffee-tests/tests/wide.py`.

# Deffee (Dynamic Engine For Flagging Erratic Events)

PSARS's anomaly engine: learns how one person normally moves (GPS + motion), notices when
something is off, and gets better from their answers. Started 2026-12-13. Standalone for now;
**not yet connected to PSARS** (`../PSARS-rest-api`, `../p-sars`).

Public promise: `../PSARS-reports/psars-ai-engine.html`. Keep to it, above all: the AI can
**never cancel or lower an alert**; only the person can say they're safe.

## Commands

- `python run_tests.py`: all pass/fail tests (~15 s, free, no packages needed). Writes `last-run.md`.
- `python run_tests.py --live <gcp-project>`: also makes real Gemini calls. Uses the gcloud sign-in;
  the project needs the Vertex AI API on.
- `python tests/wide.py`: 72 random people, ~620 abductions, harmless trips too (~5 min). How often
  it's right. `--days 56` teaches each person for longer first.

## How it works

1. `deffee/engine.py`, every ping, no AI: speed against this person's normal for this hour of the
   week, walking then suddenly at car speed, unfamiliar route, long stop somewhere new, quiet hour.
   Points: 2 = notice, 4 = check-in. `check_silence()` must run on a timer.
   It also learns where this person normally gets into vehicles: a usual bus stop is fine, unless
   the ride then leaves their usual ground by 3 km (the wrong bus).
2. `deffee/second_opinion.py`: Gemini, once when a check-in opens. Only writes the message
   contacts get if it becomes an alert; never changes the level. Sent no name, id or coordinates.
3. Check-in buzzes every 30 s; unanswered after the wait, or "help" = alert. Wait starts at 3 min and
   shrinks to 3x their usual answer time (min 1 min) after ~6 answers; a missed one resets it.
   "I'm fine" = learned as normal. App must call `check_in_tick()` every few seconds and pass `now` to `answer()`.

**Head start (owner, 2026-12-13):** for the first 14 days it only learns and sends nothing, so it
doesn't raise false alarms. The panic button covers that time; the app must say so plainly.
Only days with 12+ hours of pings count. Unused 30+ days: 7 more learning days first (2026-12-21).

**Gemini's job (owner, 2026-12-21):** message for contacts only. It no longer raises alerts: in the
live test it raised 5 of 6 harmless taxi trips (same facts as an abduction). Detecting stays in Deffee.

**Duress PIN (owner, 2026-12-21):** `answer(..., duress=True)`. Phone shows the same as "I'm fine";
contacts get a silent alert (`Verdict.silent`: send nothing to the person's own devices). Nothing
learned; later "I'm fine" ignored; only `resolve()` (contact/responder) ends it. Deffee never sees the
PIN: the app/backend stores it hashed and checks it.

Learning: one sample per finished hour (not per ping), only from moments that weren't check-ins.

## Connected to PSARS (live 2026-12-21: psars-api rev 00007, scheduler job `deffee-tick`)

- `PSARS-rest-api/deffee/` is a COPY of `deffee/deffee/`: copy again after changes
  (`test_deffee_link.py` fails if they differ). Glue: `deffee_link.py`; hooks in `main.py`.
- State + profile in backend-only `devices/{id}/deffee/{state,profile}` as JSON strings (state on the
  device doc would make every app listener download it each ping). Profile cached per instance.
- Alerts go through `deffee_panic` -> existing `dispatchPanicAlerts`. App side: React Native guide §17.

## Known limits

- All tests use made-up people. Real pings will be messier; thresholds need tuning on real data.
- A harmless taxi or bus ride somewhere new looks the same as an abduction, so it nearly always
  gets an "Are you okay?". Someone who does it often is asked less.
- Driven off in their own vehicle by day is at most a notice: there is no pickup to see.
- A notice is still learned from, so a place held at notice level turns familiar after two days.
- The device sends no speed yet; it's worked out from positions. Accelerometer data isn't used yet.

## Safety gaps closed 2026-12-22 (PSARS side)
- Turning learning off or changing PINs needs the current safe PIN; duress PIN there = "ok" + silent alert, nothing changed.
- Silent alerts live in `devices/{id}/silent_alerts` (contacts only by rules); nothing about them reaches the owner's phone.
- Alert history stores Deffee's reasons and message. A unit can't be removed while a check-in or alert is open.
- Tests: `PSARS-rest-api/Cloud-functions/test_alerts.js` runs the real functions + rules on the emulator.
