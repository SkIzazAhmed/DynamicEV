"""Daily live-run budget (A11). Live Gemini runs are counted per calendar day."""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

RUNS_DIR = Path(os.getenv("DYNAMIC_RUNS_DIR", Path(__file__).resolve().parents[2] / "runs"))


def daily_limit() -> int:
    return int(os.getenv("DYNAMIC_DAILY_LIVE_RUNS", "15"))


def _path() -> Path:
    return RUNS_DIR / "quota.json"


def used_today() -> int:
    try:
        data = json.loads(_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return 0
    return int(data.get(date.today().isoformat(), 0))


def remaining() -> int:
    return max(0, daily_limit() - used_today())


def consume() -> None:
    """Count one live run. Raises if today's budget is spent."""
    if remaining() <= 0:
        raise QuotaExceeded(
            f"Daily live-run limit ({daily_limit()}) reached. Use scripted or replay mode, "
            "or raise DYNAMIC_DAILY_LIVE_RUNS if AI Studio allows more.")
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    key = date.today().isoformat()
    data[key] = int(data.get(key, 0)) + 1
    _path().write_text(json.dumps(data, indent=2))


class QuotaExceeded(RuntimeError):
    pass
