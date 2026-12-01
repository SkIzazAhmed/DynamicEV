"""Command line for trying the agent.

  python -m dynamic_agent.cli plan                      # offline, FakeModel, mock core
  python -m dynamic_agent.cli plan --offline C06        # force a charger offline
  python -m dynamic_agent.cli plan --live               # Gemini (needs GEMINI_API_KEY)
  python -m dynamic_agent.cli plan --auto approve       # answer approvals without prompting
  python -m dynamic_agent.cli drive scenarios/offline_hassan.json            # plan, then drive it
  python -m dynamic_agent.cli drive scenarios/offline_hassan.json --auto approve --live
  python -m dynamic_agent.cli replay runs/last.json     # reproduce a saved run, no API calls
"""
import argparse
import json
import os
import sys

from .api import DynAmic, replay
from .mock_core import MockCore
from .models import FakeModel, GeminiModel
from .simulator import load_scenario


def show(res):
    print(json.dumps(res, indent=1)[:4000])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dynamic_agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--car", default="Tata Nexon EV 45")
    p.add_argument("--battery", type=float, default=90)
    p.add_argument("--origin", default="Bengaluru")
    p.add_argument("--destination", default="Mangaluru")
    p.add_argument("--depart", default="2026-11-20T18:30")
    p.add_argument("--mode", default="fastest", choices=["fastest", "night"])
    p.add_argument("--offline", nargs="*", default=[], help="charger ids to force offline")
    p.add_argument("--live", action="store_true")
    p.add_argument("--auto", choices=["approve", "reject"])
    p.add_argument("--save", default="runs/last.json")
    dv = sub.add_parser("drive")
    dv.add_argument("scenario")
    dv.add_argument("--live", action="store_true")
    dv.add_argument("--auto", choices=["approve", "reject"])
    dv.add_argument("--save", default="runs/last.json")
    r = sub.add_parser("replay")
    r.add_argument("path")
    a = ap.parse_args(argv)

    if a.cmd == "replay":
        with open(a.path) as f:
            app, res = replay(json.load(f))
        print(f"replayed {len(app.run_log())} steps with no API calls")
        show(res)
        return 0

    if a.cmd == "drive":
        return drive(a)
    core = MockCore(status={c: "offline" for c in a.offline})
    model = GeminiModel() if a.live else FakeModel()
    app = DynAmic(core, model)
    res = app.plan_trip({"car": a.car, "battery_pct": a.battery, "origin": a.origin,
                         "destination": a.destination, "depart_time": a.depart, "mode": a.mode})
    while res["type"] in ("approval", "question"):
        show(res)
        if res["type"] == "approval":
            d = a.auto or input("approve / reject? ").strip()
            res = app.respond(res["approval_id"], d)
        else:
            res = app.answer(res["question_id"], input(res["question"] + " "))
    show(res)
    os.makedirs(os.path.dirname(a.save) or ".", exist_ok=True)
    app.save_log(a.save)
    print(f"\n{len(app.run_log())} steps logged to {a.save}")
    return 0


def ask(app, res, auto):
    while res.get("type") in ("approval", "question") or (res.get("type") == "drive" and res["pending"]):
        p = res["pending"] if res.get("type") == "drive" else res
        print(f"\n>> {p.get('change', {}).get('description') or p.get('question')}")
        if p["type"] == "approval":
            print(f"   because: {p['trigger']['detail']}")
            d = auto or input("   approve / reject? ").strip()
            res = app.respond(p["approval_id"], d)
        else:
            res = app.answer(p["question_id"], input("   " + p["question"] + " "))
    return res


def drive(a):
    sc = load_scenario(a.scenario)
    app = DynAmic(MockCore(), GeminiModel() if a.live else FakeModel())
    res = ask(app, app.plan_trip(sc["inputs"]), a.auto)
    if res["type"] != "plan":
        show(res)
        return 1
    print("plan:", ", ".join(f"{s['primary']['name']} ({s['primary']['charger_id']})" for s in res["plan"]["stops"]))
    d = app.start_drive(sc)
    while True:
        d = ask(app, d, a.auto)
        for e in d["new_events"]:
            print(f"  km {e['km']:>5} {e['time'][11:16]}  {e['type']:<16} {e.get('charger_id', '')} {e.get('note', '')}")
        if d["finished"]:
            break
        d = app.step_drive()
        print(f"  km {d['position_km']:>5} {d['time'][11:16]}  charge {d['charge_pct']}%")
    print("\noutcome:", d["outcome"])
    for x in d["replan_log"]:
        print(f"  re-plan {x['n']} at {x['at']}: {x['change']['description']}")
    os.makedirs(os.path.dirname(a.save) or ".", exist_ok=True)
    app.save_log(a.save)
    print(f"{len(app.run_log())} steps logged to {a.save}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
