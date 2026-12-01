"""Command line: run scenarios and replay logs without the UI.

  python -m dynamic scenarios               list drive scenarios
  python -m dynamic plan nexon 90 2026-12-05T06:00 [fastest|comfort]
  python -m dynamic drive offline_hassan    drive a scenario, auto-approving proposals
  python -m dynamic replay runs/<id>.json   re-run a saved log with no API calls
"""
import json
import sys

from . import sim
from .api import Session, replay


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "scenarios":
        for s in sim.list_scenarios():
            print(f"{s['id']:24} {s['name']}")
        return 0
    if cmd == "plan":
        car, pct, when = argv[1], float(argv[2]), argv[3]
        v = Session().plan_trip({"car": car, "battery_pct": pct, "depart_time": when,
                                 "mode": argv[4] if len(argv) > 4 else "fastest"})
    elif cmd == "drive":
        v = Session().run_scenario(argv[1])
    elif cmd == "replay":
        r = replay(argv[1])
        print("replay matched recording:", r["matched"])
        v = r["final"]
    else:
        print(__doc__)
        return 1
    print(json.dumps({k: v.get(k) for k in ("run_id", "status", "summary", "question", "replan_log")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
