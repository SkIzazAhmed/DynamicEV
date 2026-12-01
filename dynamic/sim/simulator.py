"""Drive simulator (A9). Steps the car along the route, drains the battery through the core,
charges at planned stops and fires scripted events. Fully deterministic for a scenario file."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from .. import core
from ..agent import tools as T

SCENARIO_DIR = Path(__file__).resolve().parents[2] / "scenarios"
EVENT_TYPES = {"charger_offline", "charger_occupied", "delay", "high_consumption", "status_missing",
               "traffic_change", "charger_back_online"}


def list_scenarios() -> list[dict]:
    out = []
    for p in sorted(SCENARIO_DIR.glob("*.json")):
        d = json.loads(p.read_text())
        out.append({"id": p.stem, "name": d.get("name", p.stem), "description": d.get("description", "")})
    return out


def load_scenario(scenario) -> dict:
    if isinstance(scenario, dict):
        sc = scenario
    else:
        p = Path(scenario)
        if not p.exists():
            p = SCENARIO_DIR / f"{scenario}.json"
        sc = json.loads(p.read_text())
        sc.setdefault("id", p.stem)
    for ev in sc.get("events", []):
        if ev["type"] not in EVENT_TYPES:
            raise ValueError(f"unknown event type {ev['type']}")
    return sc


def init_drive(state, scenario: dict) -> dict:
    i = state["inputs"]
    state["drive"] = {
        "scenario": scenario.get("id", scenario.get("name")), "step_km": float(scenario.get("step_km", 20)),
        "position_km": 0.0, "battery_pct": float(i["battery_pct"]), "clock": i["depart_time"],
        "consumption_factor": 1.0, "events": [dict(e, fired=False) for e in scenario.get("events", [])],
        "completed_stops": [], "step": 0, "status": "driving", "trace": [], "new_events": [],
    }
    return state["drive"]


def _apply_event(state, ev) -> str:
    w = T.world(state)
    d = state["drive"]
    t = ev["type"]
    c = ev.get("charger")
    if t == "charger_offline":
        w.status_overrides[c] = "offline"
        msg = f"{c} went offline"
    elif t == "charger_back_online":
        w.status_overrides[c] = "available"
        msg = f"{c} back online"
    elif t == "charger_occupied":
        w.status_overrides[c] = "occupied"
        w.wait_overrides[c] = int(ev.get("wait_min", 30))
        msg = f"{c} occupied, about {w.wait_overrides[c]} min wait"
    elif t == "status_missing":
        w.status_overrides[c] = "unknown"
        msg = f"{c} stopped reporting status"
    elif t == "traffic_change":
        w.traffic_overrides[ev["segment"]] = ev["level"]
        msg = f"traffic on {ev['segment']} now {ev['level']}"
    elif t == "delay":
        d["clock"] = core.fmt_dt(core.to_dt(d["clock"]) + timedelta(minutes=ev["minutes"]))
        msg = f"delayed {ev['minutes']} min ({ev.get('reason', 'unspecified')})"
    elif t == "high_consumption":
        d["consumption_factor"] = float(ev["factor"])
        msg = f"consumption now x{ev['factor']} ({ev.get('reason', 'unspecified')})"
    T.save_world(state, w)
    return msg


def step(state) -> dict:
    """Advance one step. Returns a list of what happened. Does not call the agent."""
    d = state["drive"]
    d["new_events"] = []
    if d["status"] in ("arrived", "stranded"):
        return d
    route = T.route_with_chargers(state, state["route_id"])
    car = state["car"]
    dest = core.route_length(route)
    pos = d["position_km"]
    rem = T.remaining_stops(state)
    w = T.world(state)
    next_stop = rem[0][1] if rem else None
    # a car waiting at an offline charger does not move until the plan changes
    if next_stop and abs(next_stop["km"] - pos) < 1e-6 and w.status_overrides.get(next_stop["charger_id"]) == "offline":
        d["new_events"].append({"type": "waiting", "detail": f"waiting at {next_stop['name']} (offline)"})
        return d
    target_km = min(pos + d["step_km"], next_stop["km"] if next_stop else dest, dest)
    trav = core.traverse(car, route, pos, target_km, core.to_dt(d["clock"]), d["consumption_factor"],
                         w.traffic_overrides)
    d["battery_pct"] = round(d["battery_pct"] - trav["energy_pct"], 2)
    d["clock"] = core.fmt_dt(trav["arrival"])
    d["position_km"] = round(target_km, 2)
    d["step"] += 1
    for ev in d["events"]:
        if not ev["fired"] and ev.get("at_km", 0) <= d["position_km"] + 1e-6:
            ev["fired"] = True
            d["new_events"].append({"type": ev["type"], "at_km": ev.get("at_km"), "detail": _apply_event(state, ev)})
    if d["battery_pct"] <= 0:
        d["status"] = "stranded"
        d["new_events"].append({"type": "stranded", "detail": "battery empty"})
    elif next_stop and abs(next_stop["km"] - d["position_km"]) < 1e-6:
        w = T.world(state)
        if w.status_overrides.get(next_stop["charger_id"]) != "offline":
            charger = next(c for c in route["chargers"] if c["id"] == next_stop["charger_id"])
            wait = w.wait_overrides.get(next_stop["charger_id"], 0)
            target = max(next_stop["target_pct"], d["battery_pct"])
            cmin = core.charge_minutes(car, charger, max(d["battery_pct"], 0), target)
            d["clock"] = core.fmt_dt(core.to_dt(d["clock"]) + timedelta(minutes=wait + cmin))
            d["completed_stops"].append({"charger_id": next_stop["charger_id"], "name": next_stop["name"],
                                         "arrival_pct": d["battery_pct"], "charged_to": target,
                                         "wait_min": wait, "charge_min": round(cmin)})
            d["new_events"].append({"type": "charged", "detail": f"charged at {next_stop['name']} "
                                    f"{d['battery_pct']:.0f}% -> {target}% in {cmin:.0f} min"})
            d["battery_pct"] = float(target)
    if d["position_km"] >= dest - 1e-6 and d["status"] == "driving":
        d["status"] = "arrived"
        d["new_events"].append({"type": "arrived", "detail": f"arrived with {d['battery_pct']:.0f}%"})
    d["trace"].append({"step": d["step"], "km": d["position_km"], "battery_pct": d["battery_pct"],
                       "clock": d["clock"]})
    return d
