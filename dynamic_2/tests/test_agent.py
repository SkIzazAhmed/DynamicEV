import json

import pytest

from dynamic_agent.agent import MAX_REPLANS, Agent
from dynamic_agent.api import DynAmic, replay
from dynamic_agent.checks import filter_output
from dynamic_agent.mock_core import MockCore
from dynamic_agent.models import FakeModel, GeminiModel

TRIP = {"car": "Tata Nexon EV 45", "battery_pct": 90, "origin": "Bengaluru", "destination": "Mangaluru",
        "depart_time": "2026-11-20T18:30"}


def app(**core_kw):
    return DynAmic(MockCore(**core_kw), FakeModel())


def tools_used(a):
    return [e["name"] for e in a.run_log() if e["kind"] == "tool"]


def test_normal_plan_runs_several_steps_and_finishes():
    a = app()
    r = a.plan_trip(TRIP)
    assert r["type"] == "plan"
    used = tools_used(a)
    assert len(set(used)) >= 6 and used[-1] == "finish" and "check_plan" in used
    for st in r["plan"]["stops"]:
        assert st["reliability"]["reasons"] and st["night_confidence"]["reasons"]
    assert r["plan"]["replan_log"] == []


def test_offline_primary_pauses_for_approval_then_switches_to_plan_b():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    assert r["type"] == "approval" and r["kind"] == "plan_b"
    assert r["trigger"]["type"] == "charger_offline" and r["change"] == r["change"] | {"from": "C06", "to": "C04"}
    assert a.state["plan"]["stops"][0]["primary"]["charger_id"] == "C06"     # nothing changed before approval
    n_before = len(a.run_log())
    r = a.respond(r["approval_id"], "approve")
    assert r["type"] == "plan"
    assert r["plan"]["stops"][0]["primary"]["charger_id"] == "C04"
    assert r["plan"]["replan_log"][0]["trigger"]["charger_id"] == "C06"
    after = [e["name"] for e in a.run_log()[n_before:] if e["kind"] == "tool"]
    assert "get_charger_status" in after and after.count("check_plan") == 1   # new stops re-checked


def test_reject_plan_b_offers_replan_then_reject_flags_the_stop():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    r = a.respond(r["approval_id"], "reject")
    assert r["type"] == "approval" and r["kind"] == "replan" and "C06" in r["change"]["description"]
    r = a.respond(r["approval_id"], "reject")
    assert r["type"] == "plan"
    assert r["plan"]["flagged"][0]["charger_id"] == "C06"
    assert "flagged" in r["plan"]["summary"]
    assert r["plan"]["replan_log"] == []


def test_reject_plan_b_then_approve_replan_avoids_failed_charger():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    r = a.respond(r["approval_id"], "reject")
    r = a.respond(r["approval_id"], "approve")
    assert r["type"] == "plan"
    assert "C06" not in [s["primary"]["charger_id"] for s in r["plan"]["stops"]]
    assert r["plan"]["replan_log"][0]["change"]["description"].startswith("Re-plan")


def test_no_plan_b_says_so_and_goes_to_replan():
    trip = TRIP | {"car": "Tata Nexon EV 30", "battery_pct": 40}
    a = app(status={"C01": "offline"})
    r = a.plan_trip(trip)
    assert a.state["plan"]["stops"][0]["plan_b"] is None
    # Only Nelamangala is reachable at 40%, so no re-plan exists either: the stop comes back flagged.
    replan = [e for e in a.run_log() if e["kind"] == "tool" and e["name"] == "propose_replan"]
    assert replan and "cannot build" in replan[0]["result"]["error"]
    assert r["type"] == "plan" and r["plan"]["flagged"][0]["charger_id"] == "C01"
    assert "flagged" in r["plan"]["summary"]
    # calling propose_plan_b directly is refused with the reason
    res = Agent(a.state, a.core, a.model)._t_propose_plan_b(0, "test")
    assert "no Plan B" in res["error"] and "none available" in res["error"]


def test_no_plan_b_but_replan_possible_asks_for_replan():
    trip = TRIP | {"car": "Tata Nexon EV 30", "battery_pct": 90}
    core = MockCore()
    plan0 = DynAmic(core, FakeModel()).plan_trip(trip)["plan"]
    a = app(status={"C05": "offline", "C03": "offline"})   # stop 1 and its Plan B both offline
    r = a.plan_trip(trip)
    assert plan0["stops"][0]["primary"]["charger_id"] == "C05"
    assert r["type"] == "approval" and r["kind"] == "replan"
    while r["type"] == "approval":       # the re-plan may land on another offline charger
        r = a.respond(r["approval_id"], "approve")
    used = [s["primary"]["charger_id"] for s in r["plan"]["stops"]]
    assert r["type"] == "plan" and "C05" not in used and "C03" not in used


def test_plan_cannot_change_without_approval():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    ag = Agent(a.state, a.core, a.model)
    assert "error" in ag._t_plan_stops("fastest")
    with pytest.raises(ValueError):
        a.respond("apr-999", "approve")
    with pytest.raises(ValueError):
        a.respond(r["approval_id"], "maybe")


def test_state_survives_json_round_trip_like_streamlit():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    saved = json.loads(json.dumps(a.state))
    b = DynAmic.from_state(saved, MockCore(status={"C06": "offline"}), FakeModel())
    r2 = b.respond(r["approval_id"], "approve")
    assert r2["type"] == "plan" and r2["plan"]["stops"][0]["primary"]["charger_id"] == "C04"


def test_replan_limit_hands_back_exactly_at_five():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    a.state["replans"] = MAX_REPLANS   # as if five re-plans already happened this trip
    a.state["pending"], a.state["phase"] = None, "running"
    a.state["history"] = a.state["history"][:1]
    a.state["plan"] = None
    r = Agent(a.state, a.core, a.model).run()
    assert r["type"] == "handed_back" and "limit" in r["reason"] and r["plan"]["stops"]


def test_unknown_car_asks_instead_of_guessing():
    a = app()
    r = a.plan_trip(TRIP | {"car": "Nexon"})
    assert r["type"] == "question" and "Nexon" in r["question"]
    assert a.state["plan"] is None
    r = a.answer(r["question_id"], "Tata Nexon EV 45")
    assert r["type"] == "plan"


def test_replay_reproduces_run_with_decisions_and_no_core():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    r = a.respond(r["approval_id"], "reject")
    r = a.respond(r["approval_id"], "approve")
    saved = json.loads(json.dumps({"inputs": a.state["inputs"], "log": a.state["log"]}))
    b, r2 = replay(saved)
    assert b.run_log() == a.run_log()
    assert r2 == r


def test_output_filter():
    out = filter_output({"summary": "This stop is safe. Drive safely. Safety first. unsafe?",
                         "score": {"value": 40, "reasons": [], "unknowns": []}})
    assert "safe" not in json.dumps(out).lower()
    assert out["score"]["reasons"]


def test_gemini_request_builds_without_network():
    m = GeminiModel(api_key="test-key")
    hist = [{"role": "user", "text": "hi"},
            {"role": "model", "text": None, "calls": [{"name": "check_plan", "args": {}, "sig": "AAEC"}]},
            {"role": "tool", "results": [{"name": "check_plan", "response": {"passed": True}}]}]
    contents = m._contents(hist)
    assert contents[1].parts[0].thought_signature == b"\x00\x01\x02"


def test_approval_requests_are_in_the_run_log():
    a = app(status={"C06": "offline"})
    r = a.plan_trip(TRIP)
    req = [e for e in a.run_log() if e["kind"] == "approval_requested"]
    assert len(req) == 1 and req[0]["approval_id"] == r["approval_id"] and req[0]["proposal"] == "plan_b"
    tool = [e for e in a.run_log() if e["kind"] == "tool" and e["name"] == "propose_plan_b"]
    assert tool[-1]["result"] == {"pending_approval": r["approval_id"]}


def test_bad_tool_arguments_go_back_to_the_model():
    a = app()
    a.plan_trip(TRIP)
    res = Agent(a.state, a.core, a.model)._dispatch({"name": "get_vehicle", "args": {"model": "x"}})
    assert "bad arguments" in res["error"]
