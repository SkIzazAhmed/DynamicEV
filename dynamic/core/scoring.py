"""Reliability and night-confidence scores. Every score carries at least one reason."""
from __future__ import annotations

from .energy import is_open, to_dt

RELIABILITY_THRESHOLD = 50


def _clamp(v: float) -> int:
    return int(max(0, min(100, round(v))))


def score_reliability(charger: dict, status: str | None, reviews: dict | None) -> dict:
    reasons, unknowns = [], []
    value = 70.0
    if status == "offline":
        return {"value": 0, "reasons": ["charger reported offline"], "unknowns": []}
    if status == "available":
        value += 15
        reasons.append("reported available")
    elif status == "occupied":
        value -= 10
        reasons.append("reported occupied, expect a wait")
    else:
        value -= 10
        unknowns.append("live status")
        reasons.append("no live status reported")

    if not reviews:
        unknowns.append("reviews")
        reasons.append("no reviews to judge by")
    else:
        rating, count = reviews.get("rating"), reviews.get("count", 0)
        if rating is None:
            unknowns.append("rating")
        else:
            value += (rating - 3.5) * 12
            reasons.append(f"rated {rating}/5 from {count} reviews")
        if count < 10:
            value -= 5
            unknowns.append("review volume (fewer than 10 reviews)")
        fails = reviews.get("recent_failures", 0)
        if fails:
            value -= fails * 8
            reasons.append(f"{fails} failure report(s) in the last 30 days")
    power = charger.get("power_kw")
    if power is not None and power < 30:
        value -= 5
        reasons.append(f"slow charger ({power} kW)")
    return {"value": _clamp(value), "reasons": reasons or ["baseline estimate"], "unknowns": unknowns}


def score_night_confidence(place: dict, arrival_time) -> dict:
    """How comfortable an arrival at this place is at the given time."""
    when = to_dt(arrival_time)
    reasons, unknowns = [], []
    hm = when.strftime("%H:%M")
    if 6 <= when.hour < 18:
        return {"value": 90, "reasons": [f"daylight arrival ({hm})"], "unknowns": []}
    value = 40.0
    reasons.append(f"arrival after dark ({hm})")
    amen = (place or {}).get("place")
    if amen is None:
        return {"value": 30, "reasons": reasons + ["no information about the site"],
                "unknowns": ["lighting", "staffing", "food"]}
    for key, pts, yes, no in (
        ("lit", 15, "site is lit", "site is not lit"),
        ("staffed", 15, "staffed at night", "not staffed"),
        ("food_late", 10, "food open late", "no late food"),
    ):
        if key not in amen:
            unknowns.append(key)
        elif amen[key]:
            value += pts
            reasons.append(yes)
        else:
            reasons.append(no)
    if amen.get("remote"):
        value -= 15
        reasons.append("remote location")
    if "hours" in place and not is_open(place, when):
        value -= 30
        reasons.append("closed at arrival time")
    return {"value": _clamp(value), "reasons": reasons, "unknowns": unknowns}
