"""Acceptance tests mapped to the PRD requirements (A1-A11). Offline: scripted model + mock tools."""
import json

import pytest

from dynamic import core
from dynamic.agent import quota
from dynamic.agent.filter import clean, contains_banned
from dynamic.api import Session, replay
from dynamic.tools import World

NEXON = {"car": "Tata Nexon EV", "battery_pct": 90, "depart_time": "2026-12-05T06:00", "mode": "fastest"}


@pytest.fixture(autouse=True)
def tmp_runs(tmp_path, monkeypatch):
    monkeypatch.setattr("dynamic.api.RUNS_DIR", tmp_path)
    monkeypatch.setattr(quota, "RUNS_DIR", tmp_path)


def tool_names(sess):
    return [e["name"] for e in sess.state["log"] if e["kind"] == "tool"]


# ---------------------------------------------------------------- core
def test_core_reserve_and_range():
    assert core.reserve_for("low") == {"reserve_pct": 15, "traffic_known": True}
    assert core.reserve_for("heavy")["reserve_pct"] == 25
    assert core.reserve_for(None) == {"reserve_pct": 25, "traffic_known": False}
    car = World().vehicle_spec("nexon")["data"]
    assert 200 < core.usable_range(car, 90, 15) < 260


def test_core_plan_is_deterministic():
    w = World()
    car = w.vehicle_spec("nexon")["data"]
    route = [r for r in w.routing("Bengaluru", "Mangaluru")["data"] if r["id"] == "nh75_shiradi"][0]
    route["chargers"] = w.charger_search("nh75_shiradi")["data"]
    a = core.plan_stops(car, 90, route, "2026-12-05T06:00", "fastest")
    b = core.plan_stops(car, 90, route, "2026-12-05T06:00", "fastest")
    assert a == b and a["ok"] and a["stops"]
    for leg in a["legs"]:
        assert {"distance_km", "drive_min", "reserve_pct", "traffic_level"} <= leg.keys()


def test_tools_shared_shape():
    w = World()
    for res in (w.vehicle_spec("nexon"), w.routing("Bengaluru", "Mangaluru"), w.charger_search("nh75_shiradi"),
                w.charger_status("C05"), w.place_data("C04"), w.vehicle_spec("unknown car")):
        assert set(res) == {"ok", "data", "unknown_fields", "error"}
    assert w.charger_status("C05")["unknown_fields"] == ["status"]


# ---------------------------------------------------------------- A1, A2, A7
def test_a1_plan_runs_several_model_chosen_steps():
    s = Session(save=False)
    v = s.plan_trip(NEXON)
    names = tool_names(s)
    assert v["status"] == "ready"
    assert len(set(names)) >= 5
    assert names[0] == "get_vehicle" and names[-1] == "finish"
    assert sum(1 for e in s.state["log"] if e["kind"] == "llm") == len(names)


def test_a2_check_step_sends_back_to_planning():
    s = Session(save=False)
    v = s.plan_trip({**NEXON, "car": "Mahindra BE 6", "battery_pct": 80})
    # the core picks a low-reliability charger; the check step catches it
    assert v["status"] == "awaiting_approval"
    assert any(t["type"] == "low_score" for t in s.state["last_triggers"])


def test_a7_no_safe_and_every_score_has_reason():
    s = Session(save=False)
    v = s.plan_trip(NEXON)
    assert not contains_banned(v) and not contains_banned(s.run_log())
    for stop in v["plan"]["stops"]:
        for k in ("reliability", "night_confidence"):
            assert stop[k]["reasons"], k
    assert clean("This stop is safe and safely lit") == "This stop is within limits and with margin lit"
    assert clean({"value": 3, "reasons": [], "unknowns": []})["reasons"]


# ---------------------------------------------------------------- A3, A4
def test_a3_a4_plan_b_needs_approval_then_resumes():
    s = Session(save=False)
    s.plan_trip(NEXON)
    s.start_drive({"inputs": NEXON, "step_km": 20,
                   "events": [{"at_km": 120, "type": "charger_offline", "charger": "C04"}]})
    for _ in range(10):
        v = s.step_drive()
        if v["status"] == "awaiting_approval":
            break
    appr = v["pending_approval"]
    assert appr["type"] == "switch_charger" and appr["from"] == "Hassan Bypass Supercharge"
    # paused: stepping does not move the car
    km = v["drive"]["position_km"]
    assert s.step_drive()["drive"]["position_km"] == km
    v = s.respond(appr["id"], "approve")
    assert v["status"] == "driving"
    assert v["plan"]["stops"][0]["charger_id"] == "C03"


def test_a4_reject_offers_alternative():
    s = Session(save=False)
    v = s.plan_trip({**NEXON, "car": "Mahindra BE 6", "battery_pct": 80})
    v = s.respond(v["pending_approval"]["id"], "reject")
    assert v["status"] in ("awaiting_approval", "question")
    if v["status"] == "awaiting_approval":
        assert v["pending_approval"]["type"] == "route_change"


def test_a3_no_backup_flags_stop():
    from dynamic.agent import tools as T
    s = Session(save=False)
    s.plan_trip(NEXON)
    s.state["plan"]["stops"][0]["plan_b"] = None
    out = T.t_propose_plan_b(s.state, 0, "charger_offline")
    assert out["no_backup"] and s.state["flags"][0]["charger_id"] == s.state["plan"]["stops"][0]["charger_id"]


# ---------------------------------------------------------------- A5
def test_a5_unknown_car_asks():
    s = Session(save=False)
    v = s.plan_trip({**NEXON, "car": "Flux Capacitor 3000"})
    assert v["status"] == "question" and "Flux Capacitor" in v["question"]
    v = s.answer("It's a Nexon", updates={"car": "nexon"})
    assert v["status"] == "ready"


def test_a5_missing_data_asks_without_model():
    s = Session(save=False)
    v = s.plan_trip({"car": "nexon", "depart_time": "2026-12-05T06:00"})
    assert v["status"] == "question" and "battery_pct" in v["question"]
    assert not [e for e in s.state["log"] if e["kind"] == "llm"]


# ---------------------------------------------------------------- A6
def test_a6_replan_limit_hands_back():
    s = Session(save=False)
    v = s.run_scenario("cascade_failures")
    assert v["status"] == "handed_back"
    assert len(v["replan_log"]) == 5 and "limit" in v["summary"]


# ---------------------------------------------------------------- A8
def test_a8_log_and_replay_without_api(tmp_path):
    s = Session()
    s.run_scenario("offline_hassan")
    path = tmp_path / f"{s.state['run_id']}.json"
    log = json.loads(path.read_text())
    kinds = {e["kind"] for e in log["log"]}
    assert {"llm", "tool", "decision", "approval", "drive_step"} <= kinds
    r = replay(path)
    assert r["matched"]
    assert r["final"]["status"] == s.view()["status"] == "arrived"


# ---------------------------------------------------------------- A9, A10
@pytest.mark.parametrize("name", ["baseline_nexon", "offline_hassan", "consumption_and_delay",
                                  "occupied_evening", "traffic_change", "cascade_failures"])
def test_a9_scenarios_are_deterministic(name):
    a = Session(save=False).run_scenario(name)
    b = Session(save=False).run_scenario(name)
    strip = lambda v: {k: v[k] for k in ("status", "drive", "replan_log", "plan")}
    assert strip(a) == strip(b)
    assert a["status"] in ("arrived", "handed_back")


def test_a10_rechecks_every_step():
    s = Session(save=False)
    s.run_scenario("baseline_nexon")
    steps = [e for e in s.state["log"] if e["kind"] == "drive_step"]
    checks = [e for e in s.state["log"] if e["kind"] == "tool" and e["name"] == "run_checks"]
    assert len(checks) >= len(steps)


# ---------------------------------------------------------------- A11
def test_a11_quota(monkeypatch):
    monkeypatch.setenv("DYNAMIC_DAILY_LIVE_RUNS", "2")
    quota.consume()
    quota.consume()
    with pytest.raises(quota.QuotaExceeded):
        quota.consume()
