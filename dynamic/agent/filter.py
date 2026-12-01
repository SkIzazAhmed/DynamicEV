"""Output filter (A7): no "safe" wording anywhere, and no score without a reason."""
from __future__ import annotations

import re

_REPLACEMENTS = [
    (re.compile(r"\bunsafe\b", re.I), "high-risk"),
    (re.compile(r"\bsafety\b", re.I), "margin"),
    (re.compile(r"\bsafely\b", re.I), "with margin"),
    (re.compile(r"\bsafer\b", re.I), "lower-risk"),
    (re.compile(r"\bsafest\b", re.I), "lowest-risk"),
    (re.compile(r"\bsafe\b", re.I), "within limits"),
    (re.compile(r"safe", re.I), "sound"),  # catch-all for compounds like "failsafe"
]


def clean_text(text: str) -> str:
    for pat, rep in _REPLACEMENTS:
        text = pat.sub(rep, text)
    return text


def _is_score(d: dict) -> bool:
    return "value" in d and "reasons" in d and "unknowns" in d


def clean(obj):
    """Recursively clean strings and make sure every score carries a reason."""
    if isinstance(obj, str):
        return clean_text(obj)
    if isinstance(obj, list):
        return [clean(x) for x in obj]
    if isinstance(obj, dict):
        out = {k: clean(v) for k, v in obj.items()}
        if _is_score(out) and not out["reasons"]:
            out["reasons"] = ["no reason available; treat this score as unverified"]
        return out
    return obj


def contains_banned(obj) -> bool:
    if isinstance(obj, str):
        return "safe" in obj.lower()
    if isinstance(obj, list):
        return any(contains_banned(x) for x in obj)
    if isinstance(obj, dict):
        return any(contains_banned(k) or contains_banned(v) for k, v in obj.items())
    return False
