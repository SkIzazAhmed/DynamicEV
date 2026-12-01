import json

import pytest

from dynamic_agent.agent import MAX_REPLANS
from dynamic_agent.api import DynAmic, replay
from dynamic_agent.mock_core import MockCore
from dynamic_agent.models import FakeModel
from dynamic_agent.simulator import load_scenario

TRIP = {"car": "Tata Nexon EV 45", "battery_pct": 90, "origin": "Bengaluru", "destination": "Mangaluru",
        "depart_time": "2026-11-20T18:30"}


def planned(trip=TRIP):
    app = DynAmic(MockCore(), FakeModel())
    assert app.plan_trip(trip)["type"] == "plan"
    return app


def sc(events, step_km=25):
    return {"name": "test", "step_km": step_km, "events": events}


def test_clean_drive_reaches_destination_through_planned_stops():
    app = planned()
    plan = [s["primary"]["charger_id"] for s in app.state["plan"]["stops"]]
    d = app.start_drive(sc([]))
    d = app.drive()
    assert d["finished"] and d["outcome"].startswith("arrived")
    assert [s["charger_id"] for s in d["done_stops"]] == plan and d["replan_log"] == []
    assert d["position_km"] == 352 and d["charge_pct"] > 0


def test_offline_mid_drive_pauses_the_car_for_plan_b_approval():
    app = planned()
    app.start_drive("scenarios/offline_hassan.json")
    d = app.drive()                     # stops at the first approval
    assert d["pending"]["type"] == "approval" and d["pending"]["kind"] == "plan_b"
    assert d["position_km"] == 110 and d["pending"]["change"]["to"] == "C04"
    assert d["pending"]["trigger"]["type"] == "charger_offline"
    still = app.step_drive()            # car does not move while waiting
    assert still["position_km"] == 110 and still["pending"]
    d = app.respond(d["pending"]["approval_id"], "approve")
    assert d["type"] == "drive" and d["pending"] is None and d["next_stop"]["charger_id"] == "C04"
    assert d["replan_log"][0]["at"].startswith("km 110")
    d = app.drive()
    assert d["outcome"].startswith("arrived") and d["done_stops"][0]["charger_id"] == "C04"


def test_reject_mid_drive_then_reject_replan_carries_on_and_charge_fails():
    app = planned()
    app.start_drive("scenarios/offline_hassan.json")
    d = app.drive()
    d = app.respond(d["pending"]["approval_id"], "reject")
    assert d["pending"]["kind"] == "replan"
    d = app.respond(d["pending"]["approval_id"], "reject")
    assert d["pending"] is None
    d = app.drive()
    types = [e["type"] for e in app.state["drive"]["timeline"]]
    assert "charge_failed" in types   # the driver went on to the offline charger
    assert d["finished"]


def test_same_scenario_gives_same_run():
    runs = []
    for _ in range(2):
        app = planned()
        app.start_drive("scenarios/delay_and_heat.json")
        app.drive(auto="approve")
        runs.append(json.dumps(app.run_log()))
    assert runs[0] == runs[1]


def test_delay_triggers_arrival_shift_replan():
    app = planned()
    app.start_drive(sc([{"at_km": 50, "type": "delay", "minutes": 60}]))
    d = app.drive()
    assert d["pending"]["trigger"]["type"] == "arrival_shift" and d["pending"]["kind"] == "replan"


def test_high_consumption_triggers_reserve_breach_and_recovers():
    app = planned(TRIP | {"car": "Mahindra BE 6 59", "battery_pct": 85, "depart_time": "2026-11-20T11:00"})
    app.start_drive(sc([{"at_km": 150, "type": "high_consumption", "factor": 1.35}]))
    d = app.drive()
    assert d["pending"]["trigger"]["type"] == "reserve_breach"
    d = app.drive(auto="approve")
    assert d["outcome"].startswith("arrived")
    for s in d["done_stops"]:
        assert s["arrival_pct"] >= 15


def test_status_missing_and_occupied_are_reported_not_guessed():
    app = planned()
    app.start_drive(sc([{"at_km": 10, "type": "status_missing", "charger_id": "C06"},
                        {"at_km": 20, "type": "charger_occupied", "charger_id": "C11"}]))
    d = app.drive(auto="approve")
    types = [e["type"] for e in app.state["drive"]["timeline"]]
    assert "status_missing" in types and "charger_occupied" in types
    assert "waited" in types and d["outcome"].startswith("arrived")


def test_traffic_change_updates_reserve():
    app = planned()
    app.start_drive(sc([{"at_km": 10, "type": "traffic_change", "leg_index": 4, "traffic_level": 1.0}]))
    app.drive(auto="approve")
    assert app.state["route"]["legs"][4]["traffic_level"] == 1.0


def test_replan_limit_hands_back_mid_drive():
    app = planned()
    app.start_drive(sc([{"at_km": k, "type": "delay", "minutes": 45} for k in (20, 45, 60, 80, 100, 115)], step_km=10))
    d = app.drive(auto="approve")
    assert app.state["replans"] == MAX_REPLANS
    assert d["finished"] and "limit" in d["outcome"]


def test_drive_replays_with_no_core_and_no_model():
    app = planned()
    app.start_drive("scenarios/busy_corridor.json")
    d = app.drive(auto="approve")
    saved = json.loads(json.dumps({"inputs": app.state["inputs"], "log": app.state["log"]}))
    b, d2 = replay(saved)
    assert b.run_log() == app.run_log() and d2 == d


def test_drive_state_survives_json_round_trip():
    app = planned()
    app.start_drive("scenarios/offline_hassan.json")
    d = app.drive()
    state = json.loads(json.dumps(app.state))
    core = MockCore(); core.apply_event({"type": "charger_offline", "charger_id": "C06"})
    b = DynAmic.from_state(state, core, FakeModel())
    d = b.respond(d["pending"]["approval_id"], "approve")
    assert b.drive()["outcome"].startswith("arrived")


def test_bad_scenario_is_refused():
    with pytest.raises(ValueError):
        load_scenario({"events": [{"at_km": 5, "type": "meteor"}]})
    app = DynAmic(MockCore(), FakeModel())
    with pytest.raises(ValueError):
        app.start_drive(sc([]))       # no plan yet


def test_no_charger_ahead_mid_drive_hands_back_instead_of_driving_on():
    app = planned(TRIP | {"car": "Tata Nexon EV 30", "battery_pct": 60})
    s0 = app.state["plan"]["stops"][0]
    assert (s0["primary"]["charger_id"], s0["plan_b"]["charger_id"]) == ("C02", "C01")
    app.start_drive(sc([{"at_km": 36, "type": "charger_offline", "charger_id": "C02"}]))
    d = app.drive(auto="approve")
    assert d["finished"] and "handed back" in d["outcome"]
    assert "Nelamangala" in d["outcome"] and "8 km back" in d["outcome"]
    assert not any(e["type"] == "charge_failed" for e in app.state["drive"]["timeline"])


def test_flag_message_does_not_blame_the_driver_when_nothing_was_offered():
    trip = TRIP | {"car": "Tata Nexon EV 30", "battery_pct": 40}
    app = DynAmic(MockCore(status={"C01": "offline"}), FakeModel())
    r = app.plan_trip(trip)
    assert "No alternative plan could be built" in r["plan"]["summary"]
    assert "declined" not in r["plan"]["summary"]
