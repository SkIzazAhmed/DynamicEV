"""Check step (A2) and output filter (A7). Pure functions, no model and no core calls."""
import re
from datetime import datetime

RELIABILITY_THRESHOLD = 40
ARRIVAL_SHIFT_MIN = 30


def check_plan(plan, stop_info, baseline=None):
    """plan: core plan_stops data. stop_info: {stop_index: {"status", "reliability"}} for the primary
    charger of each stop. baseline: the last approved plan, for the arrival-time check.
    Returns a list of triggers; empty means the plan passes."""
    triggers = []
    for s in plan["stops"]:
        i, cid = s["index"], s["primary"]["charger_id"]
        info = stop_info.get(i, {})
        if info.get("status") == "offline":
            triggers.append({"type": "charger_offline", "stop_index": i, "charger_id": cid,
                             "detail": f"{s['primary']['name']} is offline",
                             "plan_b": (s["plan_b"] or {}).get("charger_id")})
        elif info.get("reliability") is not None and info["reliability"] < RELIABILITY_THRESHOLD:
            triggers.append({"type": "low_reliability", "stop_index": i, "charger_id": cid,
                             "detail": f"reliability {info['reliability']} is below {RELIABILITY_THRESHOLD}",
                             "plan_b": (s["plan_b"] or {}).get("charger_id")})
        if s["arrival_pct"] < s["reserve_pct"]:
            triggers.append({"type": "reserve_breach", "stop_index": i, "charger_id": cid,
                             "detail": f"arrives at {s['arrival_pct']}% against a {s['reserve_pct']}% reserve",
                             "plan_b": (s["plan_b"] or {}).get("charger_id")})
    if baseline:
        old = {s["index"]: s for s in baseline["stops"]}
        for s in plan["stops"]:
            b = old.get(s["index"])
            if b and b["primary"]["charger_id"] == s["primary"]["charger_id"]:
                shift = (datetime.fromisoformat(s["arrival_time"]) - datetime.fromisoformat(b["arrival_time"])).total_seconds() / 60
                if abs(shift) > ARRIVAL_SHIFT_MIN:
                    triggers.append({"type": "arrival_shift", "stop_index": s["index"],
                                     "charger_id": s["primary"]["charger_id"],
                                     "detail": f"arrival moved by {round(shift)} min", "plan_b": None})
    return triggers


_SAFE = [(re.compile(r"\bsafely\b", re.I), "within reserve"),
         (re.compile(r"\bsafety\b", re.I), "confidence"),
         (re.compile(r"\bunsafe\b", re.I), "low-confidence"),
         (re.compile(r"\bsafe\b", re.I), "within reserve"),
         (re.compile(r"safe", re.I), "")]   # catch-all for any remaining substring


def filter_text(text):
    if not isinstance(text, str):
        return text
    for pat, rep in _SAFE:
        text = pat.sub(rep, text)
    return text


def filter_output(obj):
    """A7: strip 'safe' from every string, and give every score at least one reason."""
    if isinstance(obj, str):
        return filter_text(obj)
    if isinstance(obj, list):
        return [filter_output(x) for x in obj]
    if isinstance(obj, dict):
        out = {k: filter_output(v) for k, v in obj.items()}
        if "value" in out and "reasons" in out and not out["reasons"]:
            out["reasons"] = ["no signals available"]
            out.setdefault("unknowns", [])
        return out
    return obj
