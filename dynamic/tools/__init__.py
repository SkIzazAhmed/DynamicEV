"""Data tools. Each returns the shared shape {ok, data, unknown_fields, error}.

Only mock mode is implemented: it reads data/*.json plus any overrides the
drive simulator injects (charger status, traffic). Live mode returns an error
so nothing silently pretends to be live data.
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def result(ok: bool, data=None, unknown_fields=None, error: str | None = None) -> dict:
    return {"ok": ok, "data": data, "unknown_fields": list(unknown_fields or []), "error": error}


def _load(name: str) -> dict:
    with open(DATA_DIR / name, encoding="utf-8") as f:
        return json.load(f)


@dataclass
class World:
    """Mock data source plus simulator overrides. Serialisable via to_dict()."""
    mode: str = field(default_factory=lambda: os.getenv("DYNAMIC_TOOL_MODE", "mock"))
    status_overrides: dict = field(default_factory=dict)   # charger_id -> status
    wait_overrides: dict = field(default_factory=dict)     # charger_id -> minutes
    traffic_overrides: dict = field(default_factory=dict)  # segment_id -> level

    def to_dict(self) -> dict:
        return {"mode": self.mode, "status_overrides": self.status_overrides,
                "wait_overrides": self.wait_overrides, "traffic_overrides": self.traffic_overrides}

    @classmethod
    def from_dict(cls, d: dict | None) -> "World":
        return cls(**d) if d else cls()

    def _live(self, name):
        return result(False, error=f"{name}: live mode is not available in this build; use DYNAMIC_TOOL_MODE=mock")

    # ---- tools -------------------------------------------------------------
    def vehicle_spec(self, car_name: str) -> dict:
        if self.mode != "mock":
            return self._live("vehicle_spec")
        key = (car_name or "").strip().lower()
        for car in _load("cars.json")["cars"]:
            if key in (car["id"], car["name"].lower(), *car["aliases"]):
                return result(True, copy.deepcopy(car))
        return result(False, None, ["car"], f"unknown car '{car_name}'")

    def routing(self, origin: str, destination: str) -> dict:
        if self.mode != "mock":
            return self._live("routing")
        cor = _load("corridor.json")
        if origin.strip().lower() not in ("bengaluru", "bangalore") or \
                destination.strip().lower() not in ("mangaluru", "mangalore"):
            return result(False, None, ["route"], "only the Bengaluru to Mangaluru corridor is in the dataset")
        routes = []
        for r in cor["routes"]:
            r = copy.deepcopy(r)
            unknown = [s["id"] for s in r["segments"] if s["traffic"].get("base") == "unknown"
                       and s["id"] not in self.traffic_overrides]
            r["length_km"] = r["segments"][-1]["to_km"]
            r["traffic_unknown_segments"] = unknown
            routes.append(r)
        return result(True, routes, [f"traffic on {s}" for r in routes for s in r["traffic_unknown_segments"]])

    def charger_search(self, route_id: str) -> dict:
        if self.mode != "mock":
            return self._live("charger_search")
        out = []
        for c in _load("corridor.json")["chargers"]:
            if route_id in c["route_km"]:
                c = copy.deepcopy(c)
                c["km"] = c.pop("route_km")[route_id]
                out.append(c)
        return result(True, sorted(out, key=lambda c: c["km"]))

    def charger_status(self, charger_id: str) -> dict:
        if self.mode != "mock":
            return self._live("charger_status")
        chargers = {c["id"]: c for c in _load("corridor.json")["chargers"]}
        if charger_id not in chargers:
            return result(False, None, ["charger"], f"unknown charger {charger_id}")
        status = self.status_overrides.get(charger_id, chargers[charger_id].get("default_status", "unknown"))
        wait = self.wait_overrides.get(charger_id, 0)
        if status in (None, "unknown"):
            return result(True, {"charger_id": charger_id, "status": None, "wait_min": None}, ["status"])
        return result(True, {"charger_id": charger_id, "status": status, "wait_min": wait})

    def place_data(self, charger_id: str) -> dict:
        if self.mode != "mock":
            return self._live("place_data")
        for c in _load("corridor.json")["chargers"]:
            if c["id"] == charger_id:
                data = {"charger_id": charger_id, "town": c.get("town"), "hours": c.get("hours"),
                        "place": c.get("place"), "reviews": c.get("reviews")}
                missing = [k for k in ("place", "reviews") if not c.get(k)]
                return result(True, data, missing)
        return result(False, None, ["place"], f"unknown charger {charger_id}")
