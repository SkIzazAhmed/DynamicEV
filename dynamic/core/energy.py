"""Range, reserve, energy and time maths. All numbers the agent shows come from here."""
from __future__ import annotations

from datetime import datetime, timedelta

RESERVE_BY_TRAFFIC = {"low": 15, "moderate": 20, "heavy": 25}
UNKNOWN_TRAFFIC_RESERVE = 25  # be conservative when traffic is not known
SPEED_FACTOR = {"low": 1.0, "moderate": 0.8, "heavy": 0.6, "unknown": 0.85}
TRAFFIC_RANK = {"low": 0, "moderate": 1, "heavy": 2, "unknown": 3}


def to_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def fmt_dt(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M")


def usable_range(car: dict, battery_pct: float, reserve_pct: float, consumption_factor: float = 1.0) -> float:
    """Kilometres available before the battery drops to the reserve, on flat road."""
    usable_pct = max(0.0, float(battery_pct) - float(reserve_pct))
    kwh = usable_pct / 100.0 * car["usable_kwh"]
    km = kwh * 1000.0 / (car["consumption_wh_per_km"] * consumption_factor)
    return round(km, 1)


def reserve_for(traffic_level: str | None) -> dict:
    """Reserve percentage for a traffic level, and whether traffic was known."""
    if traffic_level in RESERVE_BY_TRAFFIC:
        return {"reserve_pct": RESERVE_BY_TRAFFIC[traffic_level], "traffic_known": True}
    return {"reserve_pct": UNKNOWN_TRAFFIC_RESERVE, "traffic_known": False}


def traffic_level(segment: dict, when: datetime, overrides: dict | None = None) -> str:
    if overrides and segment["id"] in overrides:
        return overrides[segment["id"]]
    t = segment.get("traffic", {})
    hour = when.hour + when.minute / 60.0
    for start, end in t.get("peak", []):
        if start <= hour < end:
            return t.get("peak_level", t.get("base", "unknown"))
    return t.get("base", "unknown")


def segment_at(route: dict, km: float) -> dict:
    segs = route["segments"]
    for seg in segs:
        if seg["from_km"] <= km < seg["to_km"]:
            return seg
    return segs[-1]


def route_length(route: dict) -> float:
    return route["segments"][-1]["to_km"]


def traverse(car: dict, route: dict, start_km: float, end_km: float, start_time: datetime,
             consumption_factor: float = 1.0, traffic_overrides: dict | None = None) -> dict:
    """Walk the route between two points. Returns energy used (% of battery), minutes,
    arrival time and the worst traffic level seen."""
    pct = 0.0
    minutes = 0.0
    worst = "low"
    seen_segments = []
    clock = start_time
    for seg in route["segments"]:
        a = max(start_km, seg["from_km"])
        b = min(end_km, seg["to_km"])
        if b <= a:
            continue
        dist = b - a
        level = traffic_level(seg, clock, traffic_overrides)
        if TRAFFIC_RANK[level] > TRAFFIC_RANK[worst]:
            worst = level
        speed = seg["speed_kmph"] * SPEED_FACTOR[level]
        seg_min = dist / speed * 60.0
        # heavy traffic costs a little extra energy (stop-start), terrain scales it
        traffic_energy = 1.05 if level == "heavy" else 1.0
        wh = dist * car["consumption_wh_per_km"] * seg["terrain_factor"] * traffic_energy * consumption_factor
        pct += wh / 1000.0 / car["usable_kwh"] * 100.0
        minutes += seg_min
        clock = clock + timedelta(minutes=seg_min)
        seen_segments.append({"id": seg["id"], "traffic_level": level})
    return {
        "energy_pct": pct,
        "minutes": minutes,
        "arrival": start_time + timedelta(minutes=minutes),
        "worst_traffic": worst,
        "segments": seen_segments,
    }


def reserve_at(route: dict, km: float, when: datetime, traffic_overrides: dict | None = None) -> dict:
    seg = segment_at(route, max(0.0, km - 0.01))
    level = traffic_level(seg, when, traffic_overrides)
    return {**reserve_for(level), "traffic_level": level}


def charge_minutes(car: dict, charger: dict, from_pct: float, to_pct: float) -> float:
    """Charging time with a simple taper above 80%."""
    if to_pct <= from_pct:
        return 0.0
    power = min(car["max_dc_kw"], charger["power_kw"])
    minutes = 0.0
    below = max(0.0, min(to_pct, 80.0) - from_pct)
    above = max(0.0, to_pct - max(from_pct, 80.0))
    minutes += below / 100.0 * car["usable_kwh"] / (power * 0.85) * 60.0
    minutes += above / 100.0 * car["usable_kwh"] / (power * 0.40) * 60.0
    return minutes


def is_open(charger: dict, when: datetime) -> bool:
    hours = charger.get("hours", "24h")
    if hours == "24h":
        return True
    start, end = hours
    return start <= when.hour < end
