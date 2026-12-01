"""Drive simulator (A9) and mid-drive re-checking (A10).

Steps the car along the route, updates charge through the core, and fires the scripted
events in a scenario file. At every step it re-checks the remaining stops in code
(status, predicted charge against reserve, predicted arrival time). Only when a
trigger fires does it wake the model, which then proposes Plan B or a re-plan
through the usual approval gate. That keeps live model calls to the steps that need them.

Scenario file:
{
  "name": "offline at Hassan",
  "inputs": {...trip inputs...},           # used by the CLI; the API drives the current plan
  "step_km": 25,
  "events": [
    {"at_km": 120, "type": "charger_offline",  "charger_id": "C06"},
    {"at_km": 60,  "type": "charger_occupied", "charger_id": "C04"},
    {"at_km": 90,  "type": "delay", "minutes": 45, "note": "accident near Kunigal"},
    {"at_km": 30,  "type": "high_consumption", "factor": 1.3, "note": "AC on, headwind"},
    {"at_km": 100, "type": "status_missing",   "charger_id": "C06"},
    {"at_km": 150, "type": "traffic_change",   "leg_index": 2, "traffic_level": 1.0}
  ]
}
Same scenario file and same plan give the same run: nothing here is random.
"""
import json
from datetime import datetime, timedelta

from .checks import ARRIVAL_SHIFT_MIN, check_plan

EVENT_TYPES = {"charger_offline", "charger_occupied", "delay", "high_consumption", "status_missing",
               "traffic_change", "charger_restored"}
OCCUPIED_WAIT_MIN = 20


def load_scenario(path_or_dict):
    if isinstance(path_or_dict, dict):
        sc = path_or_dict
    else:
        with open(path_or_dict) as f:
            sc = json.load(f)
    for i, e in enumerate(sc.get("events", [])):
        if e.get("type") not in EVENT_TYPES:
            raise ValueError(f"event {i}: unknown type {e.get('type')!r}")
        if "at_km" not in e:
            raise ValueError(f"event {i}: missing at_km")
    return sc


def _t(iso):
    return datetime.fromisoformat(iso)


class Simulator:
    def __init__(self, agent):
        self.a, self.s = agent, agent.s

    # ------------------------------------------------------------ start
    def start(self, scenario):
        s = self.s
        if not s or not s["plan"]:
            raise ValueError("plan the trip before starting the drive")
        if s["phase"] not in ("done",):
            raise ValueError(f"cannot start a drive while the agent is {s['phase']}")
        sc = load_scenario(scenario)
        events = sorted(enumerate(sc.get("events", [])), key=lambda x: (x[1]["at_km"], x[0]))
        s["drive"] = {
            "scenario": sc.get("name", "unnamed"), "step_km": sc.get("step_km", 25),
            "events": [dict(e, id=i) for i, e in events], "fired": [],
            "pos_km": 0, "charge_pct": float(s["inputs"]["battery_pct"]), "clock": s["route"]["depart_time"],
            "factor": 1.0, "step": 0, "finished": False, "outcome": None,
            "done_stops": [], "new_events": [], "timeline": [],
        }
        s["phase"] = "driving"
        self.a._log("drive_start", scenario=sc)
        self._fire(0)
        self._recheck()
        return self.state()

    # ------------------------------------------------------------ step
    def step(self):
        s, d = self.s, self.s["drive"]
        if d is None:
            raise ValueError("no drive in progress")
        d["new_events"] = []
        if d["finished"] or s["phase"] in ("awaiting_approval", "awaiting_answer", "handed_back"):
            if s["phase"] == "handed_back" and not d["finished"]:
                d["finished"], d["outcome"] = True, f"handed back to the driver: {s['handback_reason']}"
            return self.state()
        self.a._log("drive_step", n=d["step"] + 1)
        d["step"] += 1
        stops = s["plan"]["stops"]
        dest = s["route"]["distance_km"]
        target = min(d["pos_km"] + d["step_km"], stops[0]["primary"]["km"] if stops else dest)
        upcoming = [e["at_km"] for e in d["events"] if e["id"] not in d["fired"] and e["at_km"] > d["pos_km"]]
        if upcoming:
            target = min(target, min(upcoming))
        seg = self.a._core("drive_segment", s["car"], s["route"], d["pos_km"], target, d["factor"])["data"]
        d["charge_pct"] = round(d["charge_pct"] - seg["pct_used"], 1)
        d["clock"] = (_t(d["clock"]) + timedelta(minutes=seg["minutes"])).isoformat(timespec="minutes")
        d["pos_km"] = target
        self._fire(target)

        if d["charge_pct"] < 0:
            return self._end("ran out of charge before the next charger")
        if stops and d["pos_km"] >= stops[0]["primary"]["km"]:
            self._arrive(stops[0])
        if d["pos_km"] >= dest:
            return self._end(f"arrived at {s['route']['legs'][-1]['to']} with {d['charge_pct']}% charge")
        self._recheck()
        return self.state()

    def _arrive(self, stop):
        s, d = self.s, self.s["drive"]
        cid = stop["primary"]["charger_id"]
        st = self.a._core("charger_status", cid)
        status = st["data"]["status"] if st["ok"] else None
        arrived, arrival_pct = d["clock"], d["charge_pct"]
        if status == "offline":
            self._event({"type": "charge_failed", "charger_id": cid, "note": f"{stop['primary']['name']} was offline on arrival"})
            left = arrived
        else:
            if status == "occupied":
                d["clock"] = (_t(d["clock"]) + timedelta(minutes=OCCUPIED_WAIT_MIN)).isoformat(timespec="minutes")
                self._event({"type": "waited", "charger_id": cid, "minutes": OCCUPIED_WAIT_MIN})
            mins = self.a._core("charge_minutes", s["car"], cid, d["charge_pct"], stop["target_pct"])["data"]
            d["clock"] = (_t(d["clock"]) + timedelta(minutes=mins)).isoformat(timespec="minutes")
            d["charge_pct"] = float(stop["target_pct"])
            left = d["clock"]
            self._event({"type": "charged", "charger_id": cid, "minutes": mins, "to_pct": stop["target_pct"]})
        d["done_stops"].append({"charger_id": cid, "name": stop["primary"]["name"], "km": stop["primary"]["km"],
                                "arrived": arrived, "arrival_pct": arrival_pct, "left": left,
                                "charged": status != "offline"})
        s["plan"]["stops"] = s["plan"]["stops"][1:]
        for i, x in enumerate(s["plan"]["stops"]):
            x["index"] = i

    def _end(self, outcome):
        d = self.s["drive"]
        d["finished"], d["outcome"] = True, outcome
        self._event({"type": "drive_end", "note": outcome})
        if self.s["phase"] == "driving":
            self.s["phase"] = "done"
        return self.state()

    # ------------------------------------------------------------ events
    def _fire(self, km):
        s, d = self.s, self.s["drive"]
        for e in d["events"]:
            if e["id"] in d["fired"] or e["at_km"] > km:
                continue
            d["fired"].append(e["id"])
            t = e["type"]
            if t in ("charger_offline", "charger_occupied", "status_missing", "charger_restored"):
                self.a._core("apply_event", e)
            elif t == "delay":
                d["clock"] = (_t(d["clock"]) + timedelta(minutes=e["minutes"])).isoformat(timespec="minutes")
            elif t == "high_consumption":
                d["factor"] = float(e["factor"])
            elif t == "traffic_change":
                s["route"]["legs"][e["leg_index"]]["traffic_level"] = e["traffic_level"]
            self._event(dict(e))

    def _event(self, e):
        d = self.s["drive"]
        e = dict(e, km=d["pos_km"], time=d["clock"])
        d["new_events"].append(e)
        d["timeline"].append(e)
        self.a._log("drive_event", event=e)

    # ------------------------------------------------------------ A10 re-check
    def _recheck(self):
        s, d = self.s, self.s["drive"]
        plan, stops = s["plan"], s["plan"]["stops"]
        for st in stops:
            for cid in (st["primary"]["charger_id"], (st["plan_b"] or {}).get("charger_id")):
                if cid:
                    r = self.a._core("charger_status", cid)
                    s["status"][cid] = r["data"]["status"] if r["ok"] else None
        info = {st["index"]: {"status": s["status"].get(st["primary"]["charger_id"]),
                              "reliability": (s["reliability"].get(st["primary"]["charger_id"]) or {}).get("value")}
                for st in stops}
        triggers = [t for t in check_plan(plan, info) if t["type"] != "reserve_breach"]   # predicted below instead
        # predicted charge and time at the next stop (or the destination), with what the car is seeing now
        nxt = stops[0] if stops else None
        km = nxt["primary"]["km"] if nxt else s["route"]["distance_km"]
        seg = self.a._core("drive_segment", s["car"], s["route"], d["pos_km"], km, d["factor"])["data"]
        pred_pct = round(d["charge_pct"] - seg["pct_used"], 1)
        leg = next(l for l in s["route"]["legs"] if l["start_km"] < km <= l["end_km"])
        reserve = self.a._core("reserve_for", leg["traffic_level"], d["clock"])["data"]["reserve_pct"]
        pred_time = _t(d["clock"]) + timedelta(minutes=seg["minutes"])
        planned = _t(nxt["arrival_time"] if nxt else plan["arrival_time"])
        where = nxt["primary"]["name"] if nxt else "the destination"
        idx, cid = (nxt["index"], nxt["primary"]["charger_id"]) if nxt else (len(stops), None)
        pb = (nxt["plan_b"] or {}).get("charger_id") if nxt else None
        if pred_pct < reserve:
            triggers.append({"type": "reserve_breach", "stop_index": idx, "charger_id": cid, "plan_b": pb,
                             "detail": f"predicted {pred_pct}% at {where} against a {reserve}% reserve"})
        shift = (pred_time - planned).total_seconds() / 60
        if abs(shift) > ARRIVAL_SHIFT_MIN:
            triggers.append({"type": "arrival_shift", "stop_index": idx, "charger_id": cid, "plan_b": None,
                             "detail": f"arrival at {where} moved by {round(shift)} min"})
        for t in triggers:
            if t.get("plan_b") and s["status"].get(t["plan_b"]) == "offline":
                t["plan_b_status"] = "offline"
        ack = [tuple(x) for x in s["acknowledged"]]
        triggers = [t for t in triggers if (t["type"], t["charger_id"]) not in ack]
        self.a._log("drive_check", km=d["pos_km"], predicted_pct=pred_pct, reserve_pct=reserve,
                    triggers=triggers)
        if triggers and s["phase"] in ("driving", "done"):
            data = {"position_km": d["pos_km"], "time": d["clock"], "charge_pct": d["charge_pct"],
                    "plan": self.a._plan_brief(plan),
                    "status": {k: v for k, v in s["status"].items()}, "triggers": triggers}
            msg = (f"Drive update at km {d['pos_km']}, {d['clock'][11:16]}, charge {d['charge_pct']}%. "
                   f"The re-check of the remaining stops found {len(triggers)} trigger(s): "
                   + "; ".join(t["detail"] for t in triggers)
                   + ". Deal with them as in step 4, then check the new stops and finish. DATA: " + json.dumps(data))
            self.a.wake(msg, triggers)

    # ------------------------------------------------------------ output
    def state(self):
        s, d = self.s, self.s["drive"]
        res = self.a.response()
        nxt = s["plan"]["stops"][0] if s["plan"]["stops"] else None
        return {"type": "drive", "scenario": d["scenario"], "step": d["step"],
                "position_km": d["pos_km"], "route_km": s["route"]["distance_km"],
                "charge_pct": d["charge_pct"], "time": d["clock"], "factor": d["factor"],
                "new_events": d["new_events"],
                "pending": res if res["type"] in ("approval", "question") else None,
                "next_stop": ({"charger_id": nxt["primary"]["charger_id"], "name": nxt["primary"]["name"],
                               "km": nxt["primary"]["km"], "arrival_time": nxt["arrival_time"],
                               "plan_b": (nxt["plan_b"] or {}).get("charger_id")} if nxt else None),
                "done_stops": d["done_stops"], "replan_log": s["replan_log"],
                "finished": d["finished"], "outcome": d["outcome"] or (s["handback_reason"] if s["phase"] == "handed_back" else None)}
