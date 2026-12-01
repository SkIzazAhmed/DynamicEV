"""Stand-in for Black Magic's core and tool wrappers.

Follows the call names in the Core PRD so the real module can replace it.
ALL DATA HERE IS PLACEHOLDER: car figures, distances, chargers, reviews and
place data are invented so the agent has something to call. Do not quote
any number from this file in the report.

Every call returns the shared result shape (ok, data, unknown, error).
"""
from datetime import datetime, timedelta

from .result import ok, fail

# ---------------------------------------------------------------- vehicles (C1)
CARS = {
    "tata nexon ev 30": {"model": "Tata Nexon EV", "variant": "30 kWh", "usable_kwh": 28.0, "km_per_kwh": 6.8, "dc_kw": 50},
    "tata nexon ev 45": {"model": "Tata Nexon EV", "variant": "45 kWh", "usable_kwh": 42.0, "km_per_kwh": 6.5, "dc_kw": 60},
    "mahindra be 6 59": {"model": "Mahindra BE 6", "variant": "59 kWh", "usable_kwh": 57.0, "km_per_kwh": 6.3, "dc_kw": 140},
    "mahindra be 6 79": {"model": "Mahindra BE 6", "variant": "79 kWh", "usable_kwh": 77.0, "km_per_kwh": 6.0, "dc_kw": 175},
}
ALIASES = {
    "nexon ev 30": "tata nexon ev 30", "nexon ev 30 kwh": "tata nexon ev 30", "tata nexon ev 30 kwh": "tata nexon ev 30",
    "nexon ev 45": "tata nexon ev 45", "nexon ev 45 kwh": "tata nexon ev 45", "tata nexon ev 45 kwh": "tata nexon ev 45",
    "be 6 59": "mahindra be 6 59", "be6 59": "mahindra be 6 59", "mahindra be 6 59 kwh": "mahindra be 6 59",
    "be 6 79": "mahindra be 6 79", "be6 79": "mahindra be 6 79", "mahindra be 6 79 kwh": "mahindra be 6 79",
}

# ---------------------------------------------------------------- corridor
# (start_km, end_km, from, to, speed_kmph, consumption_factor)
LEGS = [
    (0, 70, "Bengaluru", "Kunigal", 70, 1.0),
    (70, 180, "Kunigal", "Hassan", 80, 1.05),
    (180, 220, "Hassan", "Sakleshpur", 60, 1.0),
    (220, 295, "Sakleshpur", "Uppinangady", 40, 1.25),   # Shiradi Ghat
    (295, 352, "Uppinangady", "Mangaluru", 55, 1.0),
]
TOTAL_KM = LEGS[-1][1]

CHARGERS = {
    "C01": {"name": "Nelamangala Highway Plaza", "km": 28, "power_kw": 60},
    "C02": {"name": "Kunigal Bypass Hub", "km": 72, "power_kw": 50},
    "C03": {"name": "Yediyur Dhaba Charger", "km": 95, "power_kw": 30},
    "C05": {"name": "Hirisave Fuel Station", "km": 120, "power_kw": 25},
    "C04": {"name": "Channarayapatna Food Court", "km": 140, "power_kw": 60},
    "C06": {"name": "Hassan City Fast Charge", "km": 182, "power_kw": 60},
    "C07": {"name": "Alur Junction", "km": 200, "power_kw": 30},
    "C08": {"name": "Sakleshpur Hill Stop", "km": 222, "power_kw": 50},
    "C09": {"name": "Gundya Forest Checkpost", "km": 262, "power_kw": 30},
    "C10": {"name": "Uppinangady Town Charger", "km": 296, "power_kw": 60},
    "C11": {"name": "Bantwal Highway Hub", "km": 325, "power_kw": 50},
}
REVIEWS = {  # rating 1-5, days_ago
    "C01": [(4, 10), (5, 30)], "C02": [(4, 5), (3, 40)], "C03": [(2, 20)], "C04": [(5, 3), (4, 12), (4, 50)],
    "C05": [], "C06": [(4, 2), (4, 25)], "C07": [(3, 15)], "C08": [(4, 8), (5, 60)], "C09": [(2, 200)],
    "C10": [(4, 7)], "C11": [(5, 14), (4, 33)],
}
PLACES = {  # shops (name, open_hour, close_hour), hospital_km, police_km, isolated
    "C01": ([("Plaza food court", 6, 24)], 4, 3, False),
    "C02": ([("Bypass dhaba", 6, 23)], 8, 6, False),
    "C03": ([("Dhaba", 7, 22)], 15, 12, False),
    "C05": ([], None, 18, True),
    "C04": ([("Food court", 0, 24), ("Pharmacy", 8, 22)], 3, 2, False),
    "C06": ([("Cafe", 7, 23)], 2, 2, False),
    "C07": ([("Tea stall", 6, 20)], 12, None, False),
    "C08": ([("Hotel restaurant", 7, 22)], 6, 5, False),
    "C09": ([], 30, 1, True),
    "C10": ([("Bakery", 6, 21)], 5, 4, False),
    "C11": ([("Highway hub cafe", 6, 23)], 7, 6, False),
}

TARGET_PCT = 80
CHARGE_EFFICIENCY = 0.8   # share of the lower of car and charger power actually delivered


def _leg_at(km):
    for leg in LEGS:
        if leg[0] <= km <= leg[1]:
            return leg
    return LEGS[-1]


def _parse_time(t):
    return t if isinstance(t, datetime) else datetime.fromisoformat(str(t))


class MockCore:
    """status: {charger_id: 'available'|'occupied'|'offline'|None}.
    inject (C11): {(tool_name, key): 'offline'|'missing'|'timeout'}; key is a charger id or '*'."""

    def __init__(self, status=None, inject=None, routing_traffic=None):
        self.status = {cid: "available" for cid in CHARGERS}
        self.status.update(status or {})
        self.inject = dict(inject or {})
        self.routing_traffic = routing_traffic   # override per-leg traffic levels

    def _injected(self, tool, key):
        return self.inject.get((tool, key)) or self.inject.get((tool, "*"))

    # ================================================================ tools (C10)
    def vehicle_spec(self, car):
        key = " ".join(str(car).lower().replace("-", " ").split())
        key = ALIASES.get(key, key)
        if key not in CARS:
            return fail(f"unknown car or battery variant: {car!r}. Supported: {', '.join(sorted(CARS))}",
                        unknown=["car"])
        return ok({"car_id": key, **CARS[key]})

    def routing(self, origin, destination, depart_time):
        o, d = str(origin).lower(), str(destination).lower()
        if not (("bang" in o or "beng" in o) and "mang" in d):
            return fail("route is not in the corridor dataset (Bengaluru to Mangaluru only)")
        try:
            dt = _parse_time(depart_time)
        except (TypeError, ValueError):
            return fail(f"depart_time is not an ISO datetime: {depart_time!r}", unknown=["depart_time"])
        if self._injected("routing", "*") == "timeout":
            return fail("routing timed out")
        peak = 7 <= dt.hour < 10 or 17 <= dt.hour < 20
        traffic = self.routing_traffic or [0.8 if peak else 0.5, 0.2, 0.2, None, 0.5]
        legs = [{"from": f, "to": t, "start_km": a, "end_km": b, "distance_km": b - a,
                 "drive_min": round((b - a) / v * 60), "consumption_factor": c, "traffic_level": tr}
                for (a, b, f, t, v, c), tr in zip(LEGS, traffic)]
        unknown = [f"traffic_level: {l['from']} to {l['to']}" for l in legs if l["traffic_level"] is None]
        return ok({"route_id": "blr-mlr-nh75", "option": "NH75 via Hassan and Shiradi Ghat",
                   "distance_km": TOTAL_KM, "depart_time": dt.isoformat(), "legs": legs}, unknown=unknown)

    def charger_search(self, km_from, km_to):
        return ok([{"charger_id": c, **v} for c, v in CHARGERS.items() if km_from < v["km"] <= km_to])

    def charger_status(self, charger_id):
        if charger_id not in CHARGERS:
            return fail(f"unknown charger: {charger_id}")
        inj = self._injected("charger_status", charger_id)
        if inj == "timeout":
            return fail("charger_status timed out", unknown=["status"])
        state = "offline" if inj == "offline" else (None if inj == "missing" else self.status.get(charger_id))
        if state is None:
            return ok({"charger_id": charger_id, "status": None, "simulated": True}, unknown=["status"])
        return ok({"charger_id": charger_id, "status": state, "simulated": True})

    def place_data(self, charger_id):
        if charger_id not in PLACES:
            return fail(f"unknown place: {charger_id}")
        if self._injected("place_data", charger_id) == "missing":
            return ok({"charger_id": charger_id}, unknown=["shops", "hospital_km", "police_km", "isolated"])
        shops, hosp, police, isolated = PLACES[charger_id]
        unknown = [k for k, v in (("hospital_km", hosp), ("police_km", police)) if v is None]
        return ok({"charger_id": charger_id, "shops": [{"name": n, "open": a, "close": b} for n, a, b in shops],
                   "hospital_km": hosp, "police_km": police, "isolated": isolated}, unknown=unknown)

    def reviews(self, charger_id):
        return ok([{"rating": r, "days_ago": d} for r, d in REVIEWS.get(charger_id, [])])

    # ================================================================ core maths
    def reserve_for(self, traffic_level, at_time=None):
        """C3: 15% + 10 points x traffic level; no traffic data -> 25% weekends and 5-9 pm, else 15%."""
        if traffic_level is not None:
            return ok({"reserve_pct": round(15 + 10 * float(traffic_level), 1), "traffic_known": True})
        t = _parse_time(at_time) if at_time else None
        busy = t is not None and (t.weekday() >= 5 or 17 <= t.hour < 21)
        return ok({"reserve_pct": 25.0 if busy else 15.0, "traffic_known": False}, unknown=["traffic_level"])

    def usable_range(self, car, battery_pct, reserve_pct):
        """C2: km available before hitting the reserve, on flat road."""
        return ok(round(car["usable_kwh"] * max(0.0, battery_pct - reserve_pct) / 100 * car["km_per_kwh"], 1))

    def _energy_pct(self, car, route, a, b, factor=1.0):
        pct = 0.0
        for leg in route["legs"]:
            lo, hi = max(a, leg["start_km"]), min(b, leg["end_km"])
            if hi > lo:
                pct += (hi - lo) * leg["consumption_factor"] / car["km_per_kwh"] / car["usable_kwh"] * 100
        return pct * factor

    def _drive_min(self, route, a, b):
        m = 0.0
        for leg in route["legs"]:
            lo, hi = max(a, leg["start_km"]), min(b, leg["end_km"])
            if hi > lo:
                m += (hi - lo) / leg["distance_km"] * leg["drive_min"]
        return m

    def _leg_for(self, route, km):
        for leg in route["legs"]:
            if leg["start_km"] < km <= leg["end_km"]:
                return leg
        return route["legs"][0]

    def plan_stops(self, car, battery_pct, route, depart_time, mode="fastest", exclude=None, pins=None,
                   start_km=0, factor=1.0):
        """C4 + C5. exclude: charger ids not to use. pins: {stop_index: charger_id} to use at that stop
        if reachable (how the agent applies an approved Plan B switch and re-plans the rest).
        start_km / factor: plan the rest of the trip mid-drive from the car's position, with the
        consumption multiplier the simulator is seeing (depart_time is then the current time)."""
        exclude, pins = set(exclude or []), {int(k): v for k, v in (pins or {}).items()}
        t0 = _parse_time(depart_time)
        legs_out = []
        for leg in route["legs"]:
            r = self.reserve_for(leg["traffic_level"], t0)["data"]
            legs_out.append({k: leg[k] for k in ("from", "to", "distance_km", "drive_min", "traffic_level")}
                            | {"reserve_pct": r["reserve_pct"], "traffic_known": r["traffic_known"]})
        reserve_at = lambda km: self.reserve_for(self._leg_for(route, km)["traffic_level"], t0)["data"]

        pos, pct, clock, stops = start_km, float(battery_pct), t0, []
        for _ in range(10):
            dest_pct = pct - self._energy_pct(car, route, pos, TOTAL_KM, factor)
            if dest_pct >= reserve_at(TOTAL_KM)["reserve_pct"]:
                clock += timedelta(minutes=self._drive_min(route, pos, TOTAL_KM))
                return ok({"mode": mode, "legs": legs_out, "stops": stops,
                           "arrival_time": clock.isoformat(timespec="minutes"), "arrival_pct": round(dest_pct, 1)})
            reach = []
            for cid, c in CHARGERS.items():
                if c["km"] <= pos or cid in exclude:
                    continue
                arr = pct - self._energy_pct(car, route, pos, c["km"], factor)
                if arr >= reserve_at(c["km"])["reserve_pct"]:
                    reach.append((cid, c, arr))
            if not reach:
                return fail(f"no charger reachable within reserve after km {pos}", data={"stops": stops})
            idx = len(stops)
            pinned = [x for x in reach if x[0] == pins.get(idx)]
            if pinned:
                choice = pinned[0]
            elif mode == "night":
                def night(x):
                    t = clock + timedelta(minutes=self._drive_min(route, pos, x[1]["km"]))
                    return self.score_night_confidence(self.place_data(x[0])["data"], t.isoformat())["data"]["value"]
                choice = max(reach, key=lambda x: (night(x), x[1]["km"]))
            else:
                choice = max(reach, key=lambda x: x[1]["km"])
            cid, c, arr = choice
            others = [x for x in reach if x[0] != cid]
            backup = min(others, key=lambda x: abs(x[1]["km"] - c["km"])) if others else None
            clock += timedelta(minutes=self._drive_min(route, pos, c["km"]))
            power = min(car["dc_kw"], c["power_kw"]) * CHARGE_EFFICIENCY
            charge_min = round((TARGET_PCT - arr) / 100 * car["usable_kwh"] / power * 60)
            r = reserve_at(c["km"])
            stops.append({
                "index": idx,
                "primary": {"charger_id": cid, **c},
                "plan_b": ({"charger_id": backup[0], **backup[1], "arrival_pct": round(backup[2], 1)} if backup else None),
                "plan_b_note": None if backup else "none available",
                "arrival_time": clock.isoformat(timespec="minutes"),
                "arrival_pct": round(arr, 1), "target_pct": TARGET_PCT, "charge_min": charge_min,
                "reserve_pct": r["reserve_pct"], "traffic_known": r["traffic_known"],
            })
            clock += timedelta(minutes=charge_min)
            pos, pct = c["km"], float(TARGET_PCT)
        return fail("stop planner did not converge")

    # ================================================================ simulator support
    def drive_segment(self, car, route, from_km, to_km, factor=1.0):
        """Charge used (percentage points) and minutes to drive between two points."""
        return ok({"pct_used": round(self._energy_pct(car, route, from_km, to_km, factor), 2),
                   "minutes": round(self._drive_min(route, from_km, to_km), 1)})

    def charge_minutes(self, car, charger_id, from_pct, to_pct):
        c = CHARGERS[charger_id]
        power = min(car["dc_kw"], c["power_kw"]) * CHARGE_EFFICIENCY
        return ok(max(0, round((to_pct - from_pct) / 100 * car["usable_kwh"] / power * 60)))

    def apply_event(self, event):
        """Failure injection for the simulator: change what the tools report from now on."""
        t, cid = event["type"], event.get("charger_id")
        if t == "charger_offline":
            self.status[cid] = "offline"
        elif t == "charger_occupied":
            self.status[cid] = "occupied"
        elif t == "status_missing":
            self.inject[("charger_status", cid)] = "missing"
        elif t == "charger_restored":
            self.status[cid] = "available"
            self.inject.pop(("charger_status", cid), None)
        return ok({"applied": t})

    # ================================================================ scores (C6, C7)
    def score_reliability(self, charger, status, reviews):
        reasons, unknown = [], []
        base = {"available": 85, "occupied": 60, "offline": 5}.get(status)
        if base is None:
            base, _ = 55, unknown.append("live status")
            reasons.append("status not reported, so the score leans on reviews")
        else:
            reasons.append(f"simulated status is {status}")
        recent = [r["rating"] for r in reviews if r["days_ago"] <= 90]
        if recent:
            avg = sum(recent) / len(recent)
            base += (avg - 3) * 8
            reasons.append(f"{len(recent)} recent review(s), average {avg:.1f} of 5")
        else:
            unknown.append("recent reviews")
        return ok({"value": int(max(0, min(100, round(base)))), "reasons": reasons, "unknowns": unknown})

    def score_night_confidence(self, place, arrival_time):
        h = _parse_time(arrival_time).hour
        reasons, unknown = [], []
        if 6 <= h < 20:
            return ok({"value": 80, "reasons": ["arrives in daylight hours"], "unknowns": []})
        v = 50
        shops = place.get("shops")
        if shops is None:
            unknown.append("shops")
        else:
            open_now = [s["name"] for s in shops if s["open"] <= h < s["close"] or (s["open"] == 0 and s["close"] == 24)]
            if open_now:
                v += 15; reasons.append(f"open at arrival: {', '.join(open_now)}")
            else:
                v -= 10; reasons.append("no shops open at arrival")
        for key, label in (("hospital_km", "hospital"), ("police_km", "police station")):
            d = place.get(key)
            if d is None:
                unknown.append(label)
            elif d <= 10:
                v += 10; reasons.append(f"{label} {d} km away")
            elif d > 25:
                v -= 10; reasons.append(f"{label} {d} km away")
        if place.get("isolated") is None:
            unknown.append("isolation")
        elif place["isolated"]:
            v -= 15; reasons.append("isolated stretch")
        if not reasons:
            reasons.append("few signals available at this stop")
        return ok({"value": int(max(0, min(100, v))), "reasons": reasons, "unknowns": unknown})
