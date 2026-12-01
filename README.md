# DynamicEV — DynAmic, an agentic EV trip planner

DynAmic plans an EV trip on the Bengaluru → Mangaluru corridor (Tata Nexon EV or Mahindra BE 6) and keeps
re-planning while a simulated drive goes wrong: chargers go offline, queues form, consumption rises, traffic
turns heavy. The agent is a hand-written tool-calling loop on Gemini Flash. It decides what to do next and
explains the result. All range, reserve and score numbers come from the core, never from the model.

Team: Raaj Patre (frontend), Sk Izaz Ahmed (agent and drive simulator), Black Magic (core and tools).

## Quick start

```bash
git clone https://github.com/raajpatre/DynamicEV.git && cd DynamicEV
./setup.sh                      # creates .venv, installs requirements, runs the tests
source .venv/bin/activate
streamlit run app.py            # opens http://localhost:8501
```

The app runs fully offline out of the box. To use the live model, put a key from
[Google AI Studio](https://aistudio.google.com/apikey) in `.env` (`GEMINI_API_KEY=...`) and pick
"Gemini Flash (live)" in the sidebar.

Command line, no UI:

```bash
python -m dynamic scenarios
python -m dynamic plan nexon 90 2026-12-05T06:00 fastest
python -m dynamic drive offline_hassan
python -m dynamic replay runs/<run_id>.json
python -m pytest -q
```

## How it works

```
app.py (Streamlit)  ──►  dynamic/api.py   plan_trip · respond · answer · start_drive · step_drive · run_log
                              │
                              ▼
                   dynamic/agent/loop.py   model picks one tool per step → execute → log → repeat
                     │          │               pauses on approval, question, finish or hand-back
                     │          └── agent/llm.py      GeminiLLM (live) · ScriptedLLM (offline) · ReplayLLM
                     └── agent/tools.py   get_vehicle · get_routes · get_traffic_reserve · plan_stops ·
                                          check_stop · run_checks · propose_plan_b · replan_remaining ·
                                          ask_user · finish
                              │
               ┌──────────────┴──────────────┐
     dynamic/core/  (maths)          dynamic/tools/  (data, mock mode)
     usable_range · reserve_for      vehicle_spec · routing · charger_search ·
     plan_stops · score_reliability  charger_status · place_data
     score_night_confidence          → {ok, data, unknown_fields, error}
                              ▲
     dynamic/sim/simulator.py  steps the car, drains/charges through the core, fires scenario events
```

All agent state is one JSON-serialisable dict (`Session.state`), so a Streamlit rerun can keep it and hand
it back, and every run is written to `runs/<run_id>.json`.

### Model back-ends

| Back-end | When | API calls |
| --- | --- | --- |
| `gemini` | live runs; counted against `DYNAMIC_DAILY_LIVE_RUNS` per day | yes |
| `scripted` | default; a deterministic stand-in that follows the same rules as the system prompt | no |
| `replay` | reproduces any saved run step for step from its log | no |

Default model id is `gemini-flash-latest` (always the newest Flash); set `GEMINI_MODEL` to pin one.

## PRD requirements → code

| ID | Requirement | Where |
| --- | --- | --- |
| A1 | Hand-written tool loop, model picks each step | `agent/loop.py::run`, `agent/llm.py` |
| A2 | Check step: offline, low score, arrival shifted, reserve breached | `agent/tools.py::t_run_checks` |
| A3 | Plan B switching, flag when none | `t_propose_plan_b` |
| A4 | Approval gates, resume on approve, alternative on reject | `loop.respond`, `api.Session.respond` |
| A5 | Stop and ask (unknown car, missing data, low confidence) | `t_ask_user`, `api._missing_question` |
| A6 | Hand back after 5 re-plans | `MAX_REPLANS` in `agent/tools.py` |
| A7 | No "safe" in any output, every score has a reason | `agent/filter.py` (applied to every output) |
| A8 | JSON run log and replay | `runs/*.json`, `api.replay` |
| A9 | Deterministic drive simulator with scripted events | `sim/simulator.py`, `scenarios/*.json` |
| A10 | Re-check remaining stops at every step | `Session.step_drive` |
| A11 | Daily live-run budget | `agent/quota.py` |

`tests/test_agent.py` has one or more tests per requirement.

## Scenarios

| File | What happens |
| --- | --- |
| `baseline_nexon` | Nothing goes wrong; the agent re-checks every step and keeps the plan |
| `offline_hassan` | Planned Hassan charger goes offline at km 120 → Plan B proposed and approved |
| `consumption_and_delay` | BE 6, +30% consumption and a 45 min delay → arrival slips → re-plan |
| `occupied_evening` | 18:30 departure, Hassan queue of 35 min → Plan B; night-confidence scores matter |
| `traffic_change` | Traffic turns heavy near Mangaluru → higher reserve and later ETA |
| `cascade_failures` | Chargers keep failing → after 5 re-plans the agent hands back |

Add a scenario by dropping a JSON file in `scenarios/` (event types: `charger_offline`, `charger_back_online`,
`charger_occupied`, `delay`, `high_consumption`, `status_missing`, `traffic_change`).

## Data

`data/cars.json` and `data/corridor.json` are mock data for simulation. Car figures are approximate
real-world highway estimates. Charger names, power, opening hours and reviews are invented placeholders,
not real stations, and live charger status is simulated throughout. Reserve is 15% in low traffic, 20% in
moderate, 25% in heavy or unknown traffic.
