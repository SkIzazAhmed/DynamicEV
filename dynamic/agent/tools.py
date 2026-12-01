"""Tools the model can call. They read and write the serialisable trip state.

The agent never does range or score maths itself: every number here comes
from dynamic.core or from the data tools.
"""
from __future__ import annotations

import uuid

from .. import core
from ..core.scoring import RELIABILITY_THRESHOLD
from ..tools import World

MAX_REPLANS = 5
ARRIVAL_SHIFT_MIN = 20
OCCUPIED_WAIT_MIN = 20

TOOL_SPECS = [
    {"name": "get_vehicle", "description": "Look up the car's battery and consumption data. Call first.",
     "parameters": {"type": "OBJECT", "properties": {"car": {"type": "STRING", "description": "Car name as the user gave it"}}, "required": ["car"]}},
    {"name": "get_routes", "description": "Get route options for the trip with length and estimated drive time.",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "get_traffic_reserve", "description": "Traffic level per leg of a route at departure time and the battery reserve the core applies for it.",
     "parameters": {"type": "OBJECT", "properties": {"route_id": {"type": "STRING"}}, "required": ["route_id"]}},
    {"name": "plan_stops", "description": "Ask the core planner for charging stops on a route (first plan only). Returns stops with Plan B backups.",
     "parameters": {"type": "OBJECT", "properties": {"route_id": {"type": "STRING"}}, "required": ["route_id"]}},
    {"name": "check_stop", "description": "Fetch live status, place data and the core's reliability and night-confidence scores for one planned stop.",
     "parameters": {"type": "OBJECT", "properties": {"stop_index": {"type": "INTEGER"}}, "required": ["stop_index"]}},
    {"name": "run_checks", "description": "Check step over all remaining stops: offline or occupied charger, score below threshold, arrival time shifted, reserve breached, low confidence. Returns triggers with a suggested action.",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "propose_plan_b", "description": "Propose switching a stop to its prepared Plan B charger. Pauses for user approval. If no backup exists the stop is flagged.",
     "parameters": {"type": "OBJECT", "properties": {"stop_index": {"type": "INTEGER"}, "reason": {"type": "STRING"}}, "required": ["stop_index", "reason"]}},
    {"name": "replan_remaining", "description": "Ask the core to re-plan the rest of the trip from the current position, avoiding failed chargers. Pauses for user approval.",
     "parameters": {"type": "OBJECT", "properties": {"reason": {"type": "STRING"}}, "required": ["reason"]}},
    {"name": "ask_user", "description": "Stop and ask the user a question instead of guessing (unknown car, missing data, low confidence).",
     "parameters": {"type": "OBJECT", "properties": {"question": {"type": "STRING"}}, "required": ["question"]}},
    {"name": "finish", "description": "End this turn with a short summary for the user. Only allowed when run_checks has passed with no open triggers.",
     "parameters": {"type": "OBJECT", "properties": {"summary": {"type": "STRING"}}, "required": ["summary"]}},
]
TOOL_NAMES = [t["name"] for t in TOOL_SPECS]


# ---------------------------------------------------------------- helpers
def world(state) -> World:
    return World.from_dict(state["world"])


def save_world(state, w: World) -> None:
    state["world"] = w.to_dict()


def route_with_chargers(state, route_id: str) -> dict | None:
    w = world(state)
    res = w.routing(state["inputs"]["origin"], state["inputs"]["destination"])
    if not res["ok"]:
        return None
    for r in res["data"]:
        if r["id"] == route_id:
            r["chargers"] = w.charger_search(route_id)["data"]
            return r
    return None


def context(state) -> dict:
    d = state.get("drive")
    if d:
        return {"start_km": d["position_km"], "battery_pct": d["battery_pct"], "clock": d["clock"],
                "cf": d["consumption_factor"], "completed": [c["charger_id"] for c in d["completed_stops"]],
                "start_name": f"current position (km {d['position_km']:.0f})" if d["position_km"] else None}
    i = state["inputs"]
    return {"start_km": 0.0, "battery_pct": i["battery_pct"], "clock": i["depart_time"], "cf": 1.0,
            "completed": [], "start_name": None}


def remaining_stops(state) -> list[tuple[int, dict]]:
    plan = state.get("plan") or {}
    ctx = context(state)
    return [(i, s) for i, s in enumerate(plan.get("stops", []))
            if s["charger_id"] not in ctx["completed"] and s["km"] >= ctx["start_km"] - 1e-6]


def _excluded(state) -> list[str]:
    w = world(state)
    ex = {cid for cid, st in w.status_overrides.items() if st == "offline"}
    ex |= set(state.get("avoid", []))
    ex |= set(context(state)["completed"])
    return sorted(ex)


def _evaluate(state, route, charger_ids):
    ctx, w = context(state), world(state)
    return core.evaluate_itinerary(
        state["car"], route, ctx["start_km"], ctx["battery_pct"], ctx["clock"], charger_ids,
        state["inputs"]["mode"], ctx["cf"], w.traffic_overrides, _excluded(state),
        waits=w.wait_overrides, start_name=ctx["start_name"])


def _stop_brief(i, s):
    out = {"stop_index": i, "charger_id": s["charger_id"], "name": s["name"], "km": s["km"],
           "arrival_time": s["arrival_time"], "arrival_pct": s["arrival_pct"], "target_pct": s["target_pct"],
           "charge_min": s["charge_min"], "plan_b": (s["plan_b"] or {}).get("name")}
    for k in ("reliability", "night_confidence"):
        if k in s:
            out[k] = s[k]
    return out


def plan_brief(plan) -> dict:
    return {"route_id": plan["route_id"], "arrival_time": plan.get("arrival_time"),
            "arrival_pct": plan.get("arrival_pct"), "problems": plan.get("problems", []),
            "stops": [_stop_brief(i, s) for i, s in enumerate(plan.get("stops", []))]}


def _mark_plan_changed(state):
    state["checked_stops"] = []
    state["checks_fresh"] = False
    state["last_triggers"] = []


def _pending(state, kind, reason, proposal, extra=None):
    appr = {"id": "apr_" + uuid.uuid5(uuid.NAMESPACE_URL, f"{state['run_id']}:{len(state['approvals'])}").hex[:8],
            "type": kind, "reason": reason, "proposal": proposal, "created_at": context(state)["clock"],
            **(extra or {})}
    state["pending_approval"] = appr
    state["status"] = "awaiting_approval"
    return appr


def _record_replan(state, trigger, kind):
    ctx = context(state)
    state["replan_count"] += 1
    state["replan_log"].append({"n": state["replan_count"], "trigger": trigger, "kind": kind,
                                "time": ctx["clock"], "km": round(ctx["start_km"], 1)})


def _hand_back(state, why):
    state["status"] = "handed_back"
    state["summary"] = why
    return {"ok": False, "handed_back": True, "message": why}


# ---------------------------------------------------------------- tools
def t_get_vehicle(state, car):
    res = world(state).vehicle_spec(car)
    if res["ok"]:
        state["car"] = res["data"]
        state["car_lookup_failed"] = False
        d = res["data"]
        return {"ok": True, "car": d["name"], "usable_kwh": d["usable_kwh"],
                "consumption_wh_per_km": d["consumption_wh_per_km"], "max_dc_kw": d["max_dc_kw"],
                "usable_range_km_now": core.usable_range(d, state["inputs"]["battery_pct"], 15)}
    state["car_lookup_failed"] = True
    return {"ok": False, "error": res["error"], "unknown_fields": res["unknown_fields"],
            "hint": "Do not guess specs. Ask the user which supported car they drive."}


def t_get_routes(state):
    res = world(state).routing(state["inputs"]["origin"], state["inputs"]["destination"])
    if not res["ok"]:
        return {"ok": False, "error": res["error"]}
    out = []
    for r in res["data"]:
        trav = core.traverse({"usable_kwh": 1, "consumption_wh_per_km": 1}, r, 0, r["length_km"],
                             core.to_dt(state["inputs"]["depart_time"]), 1.0, world(state).traffic_overrides)
        out.append({"route_id": r["id"], "name": r["name"], "length_km": r["length_km"],
                    "est_drive_min": round(trav["minutes"]),
                    "traffic_unknown_segments": r["traffic_unknown_segments"]})
    state["routes"] = out
    return {"ok": True, "routes": out, "unknown_fields": res["unknown_fields"]}


def t_get_traffic_reserve(state, route_id):
    route = route_with_chargers(state, route_id)
    if route is None:
        return {"ok": False, "error": f"unknown route {route_id}"}
    trav = core.traverse(state["car"] or {"usable_kwh": 1, "consumption_wh_per_km": 1}, route, 0,
                         route["length_km"], core.to_dt(state["inputs"]["depart_time"]), 1.0,
                         world(state).traffic_overrides)
    legs = []
    for seg_info, seg in zip(trav["segments"], route["segments"]):
        legs.append({"segment": seg["id"], "from": seg["from"], "to": seg["to"],
                     "traffic_level": seg_info["traffic_level"], **core.reserve_for(seg_info["traffic_level"])})
    state["traffic"] = {"route_id": route_id, "segments": legs}
    return {"ok": True, "route_id": route_id, "segments": legs}


def t_plan_stops(state, route_id):
    if not state.get("car"):
        return {"ok": False, "error": "vehicle unknown; call get_vehicle or ask the user"}
    if state.get("plan"):
        return {"ok": False, "error": "a plan already exists; use run_checks, propose_plan_b or replan_remaining"}
    route = route_with_chargers(state, route_id)
    if route is None:
        return {"ok": False, "error": f"unknown route {route_id}"}
    ctx, w = context(state), world(state)
    plan = core.plan_stops(state["car"], ctx["battery_pct"], route, ctx["clock"], state["inputs"]["mode"],
                           start_km=ctx["start_km"], exclude=_excluded(state), consumption_factor=ctx["cf"],
                           traffic_overrides=w.traffic_overrides)
    if not plan["ok"] and not plan.get("stops"):
        return {"ok": False, "error": "no feasible plan on this route", "problems": plan["problems"]}
    state["route_id"] = route_id
    state["plan"] = plan
    _mark_plan_changed(state)
    return {"ok": True, **plan_brief(plan)}


def _score_stop(state, stop):
    w = world(state)
    st = w.charger_status(stop["charger_id"])
    place = w.place_data(stop["charger_id"])
    route = route_with_chargers(state, state["route_id"])
    charger = next(c for c in route["chargers"] if c["id"] == stop["charger_id"])
    status = st["data"]["status"] if st["ok"] else None
    reviews = (place["data"] or {}).get("reviews") if place["ok"] else None
    stop["status"] = status
    stop["wait_min_reported"] = (st["data"] or {}).get("wait_min") if st["ok"] else None
    stop["reliability"] = core.score_reliability(charger, status, reviews)
    stop["night_confidence"] = core.score_night_confidence(place["data"] if place["ok"] else {}, stop["arrival_time"])
    return st, place


def t_check_stop(state, stop_index):
    stops = (state.get("plan") or {}).get("stops", [])
    if not (0 <= stop_index < len(stops)):
        return {"ok": False, "error": f"no stop {stop_index}"}
    stop = stops[stop_index]
    st, place = _score_stop(state, stop)
    if stop["charger_id"] not in state["checked_stops"]:
        state["checked_stops"].append(stop["charger_id"])
    return {"ok": True, "stop_index": stop_index, "name": stop["name"], "status": stop["status"],
            "unknown_fields": st["unknown_fields"] + place["unknown_fields"],
            "reliability": stop["reliability"], "night_confidence": stop["night_confidence"]}


def t_run_checks(state):
    plan = state.get("plan")
    if not plan:
        return {"ok": False, "error": "no plan yet"}
    route = route_with_chargers(state, state["route_id"])
    rem = remaining_stops(state)
    triggers = []
    for i, s in rem:
        _score_stop(state, s)
    pred = _evaluate(state, route, [s["charger_id"] for _, s in rem])
    pred_by_id = {p["charger_id"]: p for p in pred["stops"]}
    for i, s in rem:
        p = pred_by_id.get(s["charger_id"], {})
        s["predicted"] = {k: p.get(k) for k in ("arrival_time", "arrival_pct", "target_pct", "charge_min")}
        if s["status"] == "offline":
            triggers.append({"type": "charger_offline", "stop_index": i, "charger_id": s["charger_id"],
                             "detail": f"{s['name']} reported offline", "suggested_action": "propose_plan_b"})
            continue
        wait = s.get("wait_min_reported") or 0
        if s["status"] == "occupied" and wait >= OCCUPIED_WAIT_MIN:
            triggers.append({"type": "charger_occupied", "stop_index": i, "charger_id": s["charger_id"],
                             "detail": f"{s['name']} occupied, about {wait} min wait", "suggested_action": "propose_plan_b"})
            continue
        if s["reliability"]["value"] < RELIABILITY_THRESHOLD:
            triggers.append({"type": "low_score", "stop_index": i, "charger_id": s["charger_id"],
                             "detail": f"reliability {s['reliability']['value']} below {RELIABILITY_THRESHOLD}",
                             "reasons": s["reliability"]["reasons"], "suggested_action": "propose_plan_b"})
            continue
        if p and (core.to_dt(p["arrival_time"]) - core.to_dt(s["arrival_time"])).total_seconds() / 60 > ARRIVAL_SHIFT_MIN:
            triggers.append({"type": "arrival_shifted", "stop_index": i, "charger_id": s["charger_id"],
                             "detail": f"arrival now {p['arrival_time']} vs planned {s['arrival_time']}",
                             "suggested_action": "replan_remaining"})
    for prob in pred["problems"]:
        if prob["type"] == "reserve_breached":
            detail = (f"arrival at {prob['at']} predicted at {prob['arrival_pct']}%, "
                      f"below the {prob['reserve_pct']}% reserve")
        elif prob["type"] == "hop_too_long":
            detail = f"leaving {prob['from']} needs {prob['needed_pct']}% charge, above the 95% cap"
        else:
            detail = f"{prob['at']} is closed at the predicted arrival time"
        triggers.append({"type": "closed_on_arrival" if prob["type"] == "closed_on_arrival" else "reserve_breached",
                         "detail": detail, "suggested_action": "replan_remaining"})
    notes = []
    if plan.get("arrival_time") and pred.get("arrival_time"):
        shift = (core.to_dt(pred["arrival_time"]) - core.to_dt(plan["arrival_time"])).total_seconds() / 60
        if abs(shift) >= 10:
            notes.append(f"destination ETA moved {shift:+.0f} min to {pred['arrival_time'][-5:]}")
    state["predicted_arrival"] = {"time": pred.get("arrival_time"), "pct": pred.get("arrival_pct")}
    if not triggers:
        for i, s in rem:
            if s["status"] is None and len(s["reliability"]["unknowns"]) >= 3:
                triggers.append({"type": "low_confidence", "stop_index": i, "charger_id": s["charger_id"],
                                 "detail": f"too little is known about {s['name']}: {s['reliability']['unknowns']}",
                                 "suggested_action": "ask_user"})
    state["last_triggers"] = triggers
    state["checks_fresh"] = True
    for _, s in rem:
        if s["charger_id"] not in state["checked_stops"]:
            state["checked_stops"].append(s["charger_id"])
    return {"ok": True, "triggers": triggers, "notes": notes, "remaining_stops": [_stop_brief(i, s) for i, s in rem],
            "predicted_arrival": {"time": pred.get("arrival_time"), "pct": pred.get("arrival_pct")},
            "replans_used": state["replan_count"], "replans_left": MAX_REPLANS - state["replan_count"]}


def t_propose_plan_b(state, stop_index, reason):
    stops = (state.get("plan") or {}).get("stops", [])
    if not (0 <= stop_index < len(stops)):
        return {"ok": False, "error": f"no stop {stop_index}"}
    stop = stops[stop_index]
    state["plan_b_attempted"].append(stop["charger_id"])
    if state["replan_count"] >= MAX_REPLANS:
        return _hand_back(state, f"Re-plan limit ({MAX_REPLANS}) reached. Handing back: {reason}. "
                                 f"Last known plan and checks are attached.")
    if not stop.get("plan_b"):
        state["flags"].append({"charger_id": stop["charger_id"], "name": stop["name"],
                               "reason": f"{reason}; no prepared Plan B"})
        return {"ok": False, "no_backup": True,
                "message": f"No prepared Plan B for {stop['name']}. The stop is flagged; re-plan the remaining route."}
    route = route_with_chargers(state, state["route_id"])
    ids = [s["charger_id"] for _, s in remaining_stops(state)]
    ids = [stop["plan_b"]["charger_id"] if c == stop["charger_id"] else c for c in ids]
    if stop.get("status") != "offline":  # offline chargers are excluded by status; others must be avoided
        state.setdefault("avoid", []).append(stop["charger_id"])
    proposal = _evaluate(state, route, ids)
    proposal["mode"] = state["inputs"]["mode"]
    _record_replan(state, reason, "plan_b_switch")
    appr = _pending(state, "switch_charger", reason, proposal,
                    {"stop_index": stop_index, "from": stop["name"], "to": stop["plan_b"]["name"]})
    return {"ok": True, "pending_approval": appr["id"], "from": stop["name"], "to": stop["plan_b"]["name"],
            "proposal": plan_brief(proposal), "note": "Paused until the user approves or rejects."}


def t_replan_remaining(state, reason):
    if not state.get("plan"):
        return {"ok": False, "error": "no plan yet; use plan_stops"}
    if state["replan_count"] >= MAX_REPLANS:
        return _hand_back(state, f"Re-plan limit ({MAX_REPLANS}) reached. Handing back: {reason}. "
                                 f"Last known plan and checks are attached.")
    for t in state.get("last_triggers", []):
        if t.get("charger_id") and t["type"] in ("low_score", "charger_occupied"):
            state.setdefault("avoid", []).append(t["charger_id"])
    route = route_with_chargers(state, state["route_id"])
    ctx, w = context(state), world(state)
    proposal = core.plan_stops(state["car"], ctx["battery_pct"], route, ctx["clock"], state["inputs"]["mode"],
                               start_km=ctx["start_km"], exclude=_excluded(state), consumption_factor=ctx["cf"],
                               traffic_overrides=w.traffic_overrides, start_name=ctx["start_name"])
    _record_replan(state, reason, "route_change")
    if not proposal.get("stops") and not proposal["ok"]:
        return _hand_back(state, f"No feasible re-plan from km {ctx['start_km']:.0f} at "
                                 f"{ctx['battery_pct']:.0f}%: {proposal['problems']}")
    appr = _pending(state, "route_change", reason, proposal)
    return {"ok": True, "pending_approval": appr["id"], "proposal": plan_brief(proposal),
            "note": "Paused until the user approves or rejects."}


def t_ask_user(state, question):
    state["question"] = question
    state["status"] = "question"
    return {"ok": True, "note": "Paused until the user answers."}


def t_finish(state, summary):
    if not state.get("plan"):
        return {"ok": False, "error": "no plan yet"}
    if not state.get("checks_fresh"):
        return {"ok": False, "error": "run_checks first"}
    if state.get("last_triggers"):
        return {"ok": False, "error": "open triggers remain", "triggers": state["last_triggers"]}
    unchecked = [s["name"] for _, s in remaining_stops(state) if "reliability" not in s]
    if unchecked:
        return {"ok": False, "error": f"stops not checked: {unchecked}"}
    state["summary"] = summary
    state["status"] = "driving" if state.get("drive") else "ready"
    return {"ok": True}


IMPLS = {
    "get_vehicle": t_get_vehicle, "get_routes": t_get_routes, "get_traffic_reserve": t_get_traffic_reserve,
    "plan_stops": t_plan_stops, "check_stop": t_check_stop, "run_checks": t_run_checks,
    "propose_plan_b": t_propose_plan_b, "replan_remaining": t_replan_remaining, "ask_user": t_ask_user,
    "finish": t_finish,
}
PAUSING = {"ask_user", "finish", "propose_plan_b", "replan_remaining"}


def execute(state, name, args) -> dict:
    fn = IMPLS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool {name}; available: {TOOL_NAMES}"}
    try:
        return fn(state, **(args or {}))
    except TypeError as e:
        return {"ok": False, "error": f"bad arguments for {name}: {e}"}
