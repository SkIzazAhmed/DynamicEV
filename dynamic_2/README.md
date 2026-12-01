# DynAmic: agent and drive simulator (Izaz)

Hand-written tool-calling loop on Gemini Flash, plus the drive simulator. No framework. Status as of Nov 14.

## Setup

```
pip install -r requirements.txt
python -m pytest tests                                # 29 tests, offline
python -m dynamic_agent.cli plan                      # mock trip, rule-based FakeModel
python -m dynamic_agent.cli plan --offline C06        # Hassan offline -> Plan B approval prompt
python -m dynamic_agent.cli plan --offline C06 --auto approve
GEMINI_API_KEY=... python -m dynamic_agent.cli plan --live --offline C06
python -m dynamic_agent.cli drive scenarios/offline_hassan.json              # plan, then drive, asks at each approval
python -m dynamic_agent.cli drive scenarios/delay_and_heat.json --auto approve
python -m dynamic_agent.cli replay runs/last.json     # reproduce a run, no API or core calls
python -m dynamic_agent.eval_recovery                 # 336-drive failure batch -> runs/recovery.csv
```

`runs/` has two saved sample runs: a planning run with Hassan offline, and a full drive where Hassan
goes offline at km 110 and the driver approves Plan B.

Set `DYNAMIC_MODEL` to the model id AI Studio shows for your free tier (default `gemini-flash-latest`).

## For Raaj (frontend)

```python
from dynamic_agent.api import DynAmic
from dynamic_agent.mock_core import MockCore
from dynamic_agent.models import FakeModel     # or GeminiModel(), or replay for the demo

app = DynAmic(MockCore(), FakeModel())
r = app.plan_trip({"car": "Tata Nexon EV 45", "battery_pct": 90, "origin": "Bengaluru",
                   "destination": "Mangaluru", "depart_time": "2026-11-20T18:30"})
# r["type"] is one of:
#   "plan"         r["plan"]: route_option, legs, stops (with reliability / night_confidence as
#                  value, reasons, unknowns), replan_log, flagged, summary, notes
#   "approval"     r["approval_id"], r["trigger"] (what happened), r["change"]["description"]
#                  (what will change), r["preview"] (the plan if approved)  -> app.respond(id, "approve"|"reject")
#   "question"     r["question_id"], r["question"]                          -> app.answer(id, text)
#   "handed_back"  r["reason"], r["plan"] (best plan so far)
app.run_log()    # ordered steps for the step viewer (U9)
```

Driving (U7):

```python
d = app.start_drive("scenarios/offline_hassan.json")   # after a finished plan
d = app.step_drive()
# d: position_km, route_km, charge_pct, time, new_events, next_stop, done_stops, replan_log,
#    finished, outcome, and pending (an approval or question, or None)
# While pending is set the car does not move; app.respond(...) returns the next drive state.
```

Streamlit: store `app.state` (plain JSON) in `st.session_state` and rebuild with
`DynAmic.from_state(state, core, model)` on each rerun. Nothing moves while an approval
or question is pending.

## For Black Magic (core)

`mock_core.py` follows the Core PRD names. Two additions to agree on:

- `plan_stops(..., exclude=[charger ids], pins={stop_index: charger_id})`. The agent uses
  `exclude` to re-plan around a failed charger and `pins` to apply an approved Plan B switch
  and re-plan the rest of the trip from it.
- `reserve_for(traffic_level, at_time)`. C3's no-traffic fallback depends on the time, so the
  call needs it.

For the simulator, three more:

- `plan_stops(..., start_km, factor)` plans the rest of the trip from where the car is, with the
  consumption multiplier it is seeing (`depart_time` is then the current time).
- `drive_segment(car, route, from_km, to_km, factor)` returns charge used and minutes, so the
  simulator updates charge through the core (A9).
- `charge_minutes(car, charger_id, from_pct, to_pct)`, and `apply_event(event)` for C11 failure injection.

The agent expects every core call to return the shared result shape (`ok, data, unknown, error`).
If yours return plain values, wrap them in a thin adapter rather than changing the agent.
ALL numbers in `mock_core.py` are placeholders.

## PRD coverage

| ID | State |
| --- | --- |
| A1 loop | Built; live Gemini run still to do (FakeModel is rules, not a model) |
| A2 check step | Offline charger, low reliability (< 40), reserve breach, arrival shift (> 30 min) |
| A3 Plan B switching | Built. No backup -> says so; if no re-plan exists either, the stop comes back flagged |
| A4 approval gates | Built. Every switch or re-plan pauses; reject Plan B -> offers a re-plan; reject that -> finishes with the stop flagged |
| A5 stop and ask | Unknown car or missing battery % -> question. Low-confidence questions not yet |
| A6 re-plan limit | Built; hands back after 5 |
| A7 output filter | Built on every output, including approval prompts |
| A8 log and replay | Built; replay feeds recorded approvals back in |
| A9 simulator | Built: six event types, scenario files, charge through the core; same scenario gives the same run (tested) |
| A10 mid-drive re-planning | Built. Every step re-checks the remaining stops in code (status, predicted charge vs reserve, predicted arrival); the model is only woken when a trigger fires |
| A11 quota | Live runs only with `--live`. A planning run with one Plan B is about 23 model turns with FakeModel, a full drive about 24 (Gemini can batch calls, so likely fewer). Set the daily number from AI Studio |

## Recovery batch (Nov 19)

Every car variant, starting at 60% and 90%, leaving at 08:00, 18:30 and 23:00, through seven scripted
failures, once approving every proposal and once rejecting it: 336 drives. On the mock core with
FakeModel: 159 of 168 approve-path drives recovered (reached Mangaluru, never below 15%); the other 9
were handed back because no charger ahead was reachable within reserve. No plan changed without an
approval, and all 336 replay identically. `--live` runs the same batch on Gemini (about 25 calls a drive).

Fixed on Nov 19 while running it:
- approval requests were missing from the run log (an argument clash, silently caught);
  the dispatcher now only catches real argument mistakes
- mid-drive, with nothing reachable ahead, the agent now hands back and names the nearest charger
  behind instead of letting the car drive on to the dead charger
- a flagged stop no longer says the driver declined alternatives when none could be built

## Scenario files

```json
{"name": "...", "inputs": {...trip inputs...}, "step_km": 25,
 "events": [{"at_km": 110, "type": "charger_offline", "charger_id": "C06"},
            {"at_km": 60, "type": "charger_occupied", "charger_id": "C04"},
            {"at_km": 50, "type": "delay", "minutes": 50},
            {"at_km": 150, "type": "high_consumption", "factor": 1.35},
            {"at_km": 40, "type": "status_missing", "charger_id": "C11"},
            {"at_km": 160, "type": "traffic_change", "leg_index": 2, "traffic_level": 1.0}]}
```

Three are included: `offline_hassan`, `delay_and_heat`, `busy_corridor`. The car stops at every event
km, so events land where they are scripted. An occupied charger costs a 20-minute wait; an offline
one on arrival means no charge, logged as `charge_failed`.

## Files

- `dynamic_agent/agent.py` loop, tools, approvals, state
- `dynamic_agent/checks.py` check step and output filter
- `dynamic_agent/models.py` FakeModel, ReplayModel/ReplayCore, GeminiModel
- `dynamic_agent/simulator.py` drive simulator and mid-drive re-check
- `dynamic_agent/api.py` frontend calls and replay
- `dynamic_agent/mock_core.py` stand-in core (placeholder data)
- `dynamic_agent/cli.py`, `tests/test_agent.py`, `tests/test_drive.py`, `scenarios/`
