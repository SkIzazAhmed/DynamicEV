"""Failure-recovery batch for the report.

For every car x starting battery x departure time, plan the trip, then drive it once per
failure scenario with every approval auto-approved. Also runs the reject path and checks
replay on every run.

  python -m dynamic_agent.eval_recovery                # FakeModel, mock core; writes runs/recovery.csv
  python -m dynamic_agent.eval_recovery --live         # Gemini (uses quota: ~25 calls per run)

Recovered = the drive reaches the destination, no charging stop is reached offline, and
the car never arrives anywhere below 15% (the lowest reserve the core sets).
"""
import argparse
import csv
import json
import os

from .api import DynAmic, replay
from .mock_core import CARS, MockCore
from .models import FakeModel, GeminiModel

BATTERIES = (60, 90)
DEPARTS = ("2026-11-20T08:00", "2026-11-20T18:30", "2026-11-20T23:00")
MIN_RESERVE = 15


def scenarios(plan):
    s0 = plan["stops"][0] if plan["stops"] else None
    out = []
    if s0:
        pk = s0["primary"]["km"]
        mid = max(5, pk // 2)
        out.append(("primary offline", [{"at_km": mid, "type": "charger_offline", "charger_id": s0["primary"]["charger_id"]}]))
        evs = [{"at_km": mid, "type": "charger_offline", "charger_id": s0["primary"]["charger_id"]}]
        if s0["plan_b"]:
            evs.append({"at_km": mid, "type": "charger_offline", "charger_id": s0["plan_b"]["charger_id"]})
        out.append(("primary and Plan B offline", evs))
        out.append(("status missing", [{"at_km": mid, "type": "status_missing", "charger_id": s0["primary"]["charger_id"]}]))
        out.append(("charger occupied", [{"at_km": mid, "type": "charger_occupied", "charger_id": s0["primary"]["charger_id"]}]))
    out.append(("delay 60 min", [{"at_km": 40, "type": "delay", "minutes": 60}]))
    out.append(("high consumption x1.35", [{"at_km": 60, "type": "high_consumption", "factor": 1.35}]))
    out.append(("traffic change", [{"at_km": 30, "type": "traffic_change", "leg_index": 4, "traffic_level": 1.0},
                                   {"at_km": 30, "type": "traffic_change", "leg_index": 2, "traffic_level": 1.0}]))
    return out


def run_one(car, batt, dep, name, events, decision, model_factory):
    trip = {"car": car, "battery_pct": batt, "origin": "Bengaluru", "destination": "Mangaluru", "depart_time": dep}
    app = DynAmic(MockCore(), model_factory())
    r = app.plan_trip(trip)
    if r["type"] != "plan":
        return {"result": f"plan {r['type']}"}
    app.start_drive({"name": name, "step_km": 25, "events": events})
    d = app.drive(auto=decision)
    log = app.run_log()
    tl = app.state["drive"]["timeline"]
    approvals = [e for e in log if e["kind"] == "approval_requested"]
    decisions = [e for e in log if e["kind"] == "decision"]
    min_arr = min([s["arrival_pct"] for s in d["done_stops"]] + [d["charge_pct"]])
    failed_charge = any(e["type"] == "charge_failed" for e in tl)
    arrived = bool(d["outcome"] and d["outcome"].startswith("arrived"))
    handed_back = bool(d["outcome"] and "handed back" in d["outcome"])
    approved = sum(1 for e in decisions if e["decision"] == "approve")
    # every plan change must have an approval behind it
    unapproved_changes = len(app.state["replan_log"]) - approved
    saved = json.loads(json.dumps({"inputs": app.state["inputs"], "log": log}))
    b, _ = replay(saved)
    outcome = ("recovered" if arrived and not failed_charge and min_arr >= MIN_RESERVE
               else "handed back" if handed_back else "stranded" if min_arr < 0 else "arrived with a failed charge"
               if arrived else "other")
    return {"result": "ok", "outcome": outcome, "arrived": arrived, "handed_back": handed_back, "charge_failed": failed_charge,
            "min_arrival_pct": round(min_arr, 1), "recovered": arrived and not failed_charge and min_arr >= MIN_RESERVE,
            "approvals": len(approvals), "replans": len(app.state["replan_log"]), "unapproved_changes": unapproved_changes,
            "model_turns": sum(1 for e in log if e["kind"] == "model"),
            "flagged_or_told": bool(app.state["acknowledged"]) or handed_back,
            "replay_identical": b.run_log() == log}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--out", default="runs/recovery.csv")
    a = ap.parse_args(argv)
    factory = GeminiModel if a.live else FakeModel
    rows = []
    for car in CARS:
        for batt in BATTERIES:
            for dep in DEPARTS:
                base = DynAmic(MockCore(), FakeModel()).plan_trip(
                    {"car": car, "battery_pct": batt, "origin": "Bengaluru", "destination": "Mangaluru", "depart_time": dep})
                if base["type"] != "plan":
                    continue
                for name, events in scenarios(base["plan"]):
                    for decision in ("approve", "reject"):
                        res = run_one(car, batt, dep, name, events, decision, factory)
                        rows.append({"car": car, "battery_pct": batt, "depart": dep[11:], "scenario": name,
                                     "decision": decision, **res})
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    keys = sorted({k for r in rows for k in r}, key=lambda k: list(rows[0]).index(k) if k in rows[0] else 99)
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    ok_rows = [r for r in rows if r["result"] == "ok"]
    print(f"{len(rows)} runs -> {a.out}")
    for dec in ("approve", "reject"):
        rs = [r for r in ok_rows if r["decision"] == dec]
        counts = {}
        for r in rs:
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
        print(f"{dec}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" (of {len(rs)})")
    by = {}
    for r in ok_rows:
        if r["decision"] == "approve":
            by.setdefault(r["scenario"], []).append(r)
    for sc, rs in by.items():
        print(f"  {sc:<28} recovered {sum(r['outcome'] == 'recovered' for r in rs)}/{len(rs)}  "
              f"handed back {sum(r['outcome'] == 'handed back' for r in rs)}  approvals {sum(r['approvals'] for r in rs)}  "
              f"model turns {min(r['model_turns'] for r in rs)}-{max(r['model_turns'] for r in rs)}")
    print(f"unapproved plan changes: {sum(r['unapproved_changes'] for r in ok_rows)}")
    print(f"replay identical: {sum(r['replay_identical'] for r in ok_rows)}/{len(ok_rows)}")


if __name__ == "__main__":
    main()
