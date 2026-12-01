"""Charging-stop planner. Deterministic: same inputs give the same plan."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from .energy import (charge_minutes, fmt_dt, is_open, reserve_for, route_length, to_dt,
                     traverse)

DEFAULT_TARGET_CAP = 80
MAX_TARGET = 95
BUFFER_PCT = 5


def _ceil5(x: float) -> int:
    return int(math.ceil(x / 5.0) * 5)


def _comfort_rank(ch: dict) -> float:
    p = ch.get("place", {})
    amenity = sum(1 for k in ("lit", "food_late", "staffed") if p.get(k)) - (1 if p.get("remote") else 0)
    return amenity * 2 + ch.get("reviews", {}).get("rating", 3) + ch["power_kw"] / 60.0


def _hop(car, route, a_km, b_km, t, soc, cf, tov):
    trav = traverse(car, route, a_km, b_km, t, cf, tov)
    res = reserve_for(trav["worst_traffic"])
    return trav, soc - trav["energy_pct"], res


def _choose_backup(car, route, chargers, prev_km, prev_soc, prev_time, primary, taken, exclude, dest_km, cf, tov,
                   next_km=None):
    best = None
    for c in chargers:
        if c["id"] == primary["id"] or c["id"] in taken or c["id"] in exclude:
            continue
        if not (prev_km < c["km"] < dest_km):
            continue
        trav, arr, res = _hop(car, route, prev_km, c["km"], prev_time, prev_soc, cf, tov)
        if arr < res["reserve_pct"] or not is_open(c, trav["arrival"]):
            continue
        if next_km is not None and next_km > c["km"]:  # the backup must still reach the next point
            onward = traverse(car, route, c["km"], next_km, trav["arrival"], cf, tov)
            if onward["energy_pct"] + reserve_for(onward["worst_traffic"])["reserve_pct"] > MAX_TARGET:
                continue
        dist = abs(c["km"] - primary["km"])
        if best is None or dist < best[0] or (dist == best[0] and c["km"] < best[1]["km"]):
            best = (dist, c, arr, trav)
    if best is None:
        return None
    _, c, arr, trav = best
    return {
        "charger_id": c["id"],
        "name": c["name"],
        "km": c["km"],
        "arrival_pct": round(arr, 1),
        "arrival_time": fmt_dt(trav["arrival"]),
        "km_from_primary": round(c["km"] - primary["km"], 1),
    }


def evaluate_itinerary(car: dict, route: dict, start_km: float, battery_pct: float, start_time,
                       charger_ids: list[str], mode: str = "fastest", consumption_factor: float = 1.0,
                       traffic_overrides: dict | None = None, exclude: list[str] | None = None,
                       waits: dict | None = None, start_name: str | None = None) -> dict:
    """Simulate a given sequence of charging stops and fill in every number."""
    exclude = set(exclude or [])
    waits = waits or {}
    by_id = {c["id"]: c for c in route["chargers"]}
    dest_km = route_length(route)
    points = [by_id[cid] for cid in charger_ids]
    t = to_dt(start_time)
    soc = float(battery_pct)
    pos = float(start_km)
    pos_name = start_name or (route["segments"][0]["from"] if start_km == 0 else f"km {start_km:.0f}")
    stops, legs, problems = [], [], []
    total_drive = total_charge = 0.0

    for i, ch in enumerate(points + [None]):
        to_km = dest_km if ch is None else ch["km"]
        to_name = route["segments"][-1]["to"] if ch is None else ch["name"]
        trav, arr, res = _hop(car, route, pos, to_km, t, soc, consumption_factor, traffic_overrides)
        legs.append({
            "from": pos_name, "to": to_name, "from_km": round(pos, 1), "to_km": to_km,
            "distance_km": round(to_km - pos, 1), "drive_min": round(trav["minutes"]),
            "traffic_level": trav["worst_traffic"], "reserve_pct": res["reserve_pct"],
            "traffic_known": res["traffic_known"], "departure_pct": round(soc, 1),
            "arrival_pct": round(arr, 1),
        })
        total_drive += trav["minutes"]
        if arr < res["reserve_pct"]:
            problems.append({"type": "reserve_breached", "at": to_name, "km": to_km,
                             "arrival_pct": round(arr, 1), "reserve_pct": res["reserve_pct"]})
        if ch is None:
            return {
                "ok": not problems,
                "route_id": route["id"],
                "route_name": route["name"],
                "start_km": start_km,
                "stops": stops,
                "legs": legs,
                "arrival_time": fmt_dt(trav["arrival"]),
                "arrival_pct": round(arr, 1),
                "total_drive_min": round(total_drive),
                "total_charge_min": round(total_charge),
                "problems": problems,
            }
        arrival_time = trav["arrival"]
        if not is_open(ch, arrival_time):
            problems.append({"type": "closed_on_arrival", "at": ch["name"], "km": ch["km"]})
        wait = float(waits.get(ch["id"], 0))
        # target: enough to reach the next point with its reserve plus a buffer
        next_km = dest_km if i + 1 >= len(points) else points[i + 1]["km"]
        guess_depart = arrival_time + timedelta(minutes=wait + 30)
        nxt = traverse(car, route, ch["km"], next_km, guess_depart, consumption_factor, traffic_overrides)
        need = nxt["energy_pct"] + reserve_for(nxt["worst_traffic"])["reserve_pct"] + BUFFER_PCT
        target = max(_ceil5(need), _ceil5(arr + 5))
        if target > MAX_TARGET:
            problems.append({"type": "hop_too_long", "from": ch["name"], "needed_pct": round(need, 1)})
            target = MAX_TARGET
        cmin = charge_minutes(car, ch, max(arr, 0), target)
        depart = arrival_time + timedelta(minutes=wait + cmin)
        backup = _choose_backup(car, route, route["chargers"], pos, soc, t, ch,
                                set(charger_ids), exclude, dest_km, consumption_factor, traffic_overrides, next_km)
        stops.append({
            "charger_id": ch["id"], "name": ch["name"], "town": ch.get("town"), "km": ch["km"],
            "power_kw": ch["power_kw"], "arrival_time": fmt_dt(arrival_time),
            "arrival_pct": round(arr, 1), "target_pct": target, "wait_min": round(wait),
            "charge_min": round(cmin), "depart_time": fmt_dt(depart), "plan_b": backup,
            "above_80": target > DEFAULT_TARGET_CAP,
        })
        total_charge += cmin + wait
        soc, t, pos, pos_name = float(target), depart, float(ch["km"]), ch["name"]


def plan_stops(car: dict, battery_pct: float, route: dict, depart_time, mode: str = "fastest", *,
               start_km: float = 0.0, exclude: list[str] | None = None, consumption_factor: float = 1.0,
               traffic_overrides: dict | None = None, start_name: str | None = None) -> dict:
    """Pick charging stops greedily, then evaluate them.

    mode "fastest": go as far as the reserve allows before each stop.
    mode "comfort": within the last 60 km of reach, prefer better-equipped stops.
    route must carry a "chargers" list with each charger's "km" on that route.
    """
    exclude = set(exclude or [])
    dest_km = route_length(route)
    chargers = sorted(route["chargers"], key=lambda c: c["km"])
    pos, soc, t = float(start_km), float(battery_pct), to_dt(depart_time)
    chosen: list[str] = []
    for _ in range(10):
        _, arr, res = _hop(car, route, pos, dest_km, t, soc, consumption_factor, traffic_overrides)
        if arr >= res["reserve_pct"]:
            break
        reachable = []
        for c in chargers:
            if c["id"] in exclude or c["id"] in chosen or not (pos < c["km"] < dest_km):
                continue
            trav, a, r = _hop(car, route, pos, c["km"], t, soc, consumption_factor, traffic_overrides)
            if a >= r["reserve_pct"] and is_open(c, trav["arrival"]):
                reachable.append((c, a, trav))
        if not reachable:
            return {"ok": False, "route_id": route["id"], "stops": [], "legs": [],
                    "problems": [{"type": "no_reachable_charger", "from_km": pos,
                                  "battery_pct": round(soc, 1)}]}
        farthest = max(r[0]["km"] for r in reachable)
        if mode == "comfort":
            pool = [r for r in reachable if r[0]["km"] >= farthest - 60]
            pick = max(pool, key=lambda r: (_comfort_rank(r[0]), r[0]["km"]))
        else:
            pick = max(reachable, key=lambda r: r[0]["km"])
        c, a, trav = pick
        chosen.append(c["id"])
        cmin = charge_minutes(car, c, a, DEFAULT_TARGET_CAP)
        pos, soc, t = float(c["km"]), float(DEFAULT_TARGET_CAP), trav["arrival"] + timedelta(minutes=cmin)
    args = (car, route, start_km, battery_pct, depart_time)
    kw = dict(mode=mode, consumption_factor=consumption_factor, traffic_overrides=traffic_overrides,
              exclude=list(exclude), start_name=start_name)
    result = evaluate_itinerary(*args, chosen, **kw)
    # drop stops that turn out unnecessary when an earlier stop charges a bit higher (max 90%)
    i = 0
    while i < len(chosen) and len(chosen) > 1:
        trial = chosen[:i] + chosen[i + 1:]
        alt = evaluate_itinerary(*args, trial, **kw)
        if alt["ok"] and all(s["target_pct"] <= 90 for s in alt["stops"]):
            chosen, result = trial, alt
        else:
            i += 1
    result["mode"] = mode
    return result
