"""Public interface for the frontend (Raaj): plan_trip, respond, start_drive, step_drive, run_log.

All state lives in one serialisable dict (Session.state) so a Streamlit rerun can store it
and hand it back. Every returned object passes through the output filter.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from . import sim
from .agent import loop, quota
from .agent import tools as T
from .agent.filter import clean
from .agent.llm import ReplayLLM, make_llm

RUNS_DIR = Path(os.getenv("DYNAMIC_RUNS_DIR", Path(__file__).resolve().parents[1] / "runs"))
REQUIRED = ("car", "battery_pct", "depart_time")
DEFAULTS = {"origin": "Bengaluru", "destination": "Mangaluru", "mode": "fastest"}


def _missing_question(inputs: dict) -> str | None:
    missing = [k for k in REQUIRED if inputs.get(k) in (None, "")]
    if missing:
        return f"I need {', '.join(missing)} before I can plan. Please provide {' and '.join(missing)}."
    try:
        pct = float(inputs["battery_pct"])
    except (TypeError, ValueError):
        return "What is the current battery percentage (0 to 100)?"
    if not 0 < pct <= 100:
        return "Battery percentage should be between 1 and 100. What is the current charge?"
    if inputs.get("mode", "fastest") not in ("fastest", "comfort"):
        return "Should I plan for 'fastest' or 'comfort'?"
    return None


class Session:
    def __init__(self, llm_mode: str | None = None, state: dict | None = None, llm=None, save: bool = True):
        self.llm = llm or make_llm(llm_mode)
        self.state = state
        self.save = save

    # ------------------------------------------------------------ helpers
    def _record(self, op, **args):
        self.state["actions"].append({"op": op, **copy.deepcopy(args)})

    def _persist(self):
        if not self.save or not self.state:
            return
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        path = RUNS_DIR / f"{self.state['run_id']}.json"
        path.write_text(json.dumps({"run_id": self.state["run_id"], "llm": self.state["llm"],
                                    "actions": self.state["actions"], "log": self.state["log"],
                                    "final": self.view()}, indent=1, default=str))

    def view(self) -> dict:
        s = self.state
        if s is None:
            return {"status": "empty"}
        plan = s.get("plan") or {}
        appr = s.get("pending_approval")
        appr_view = None
        if appr:
            appr_view = {k: v for k, v in appr.items() if k != "proposal"}
            appr_view["proposal"] = T.plan_brief(appr["proposal"])
            appr_view["proposal"]["legs"] = appr["proposal"].get("legs", [])
        route_name = next((r["name"] for r in (s.get("routes") or []) if r["route_id"] == s.get("route_id")), None)
        d = s.get("drive")
        out = {
            "run_id": s["run_id"], "status": s["status"], "llm": s["llm"], "inputs": s["inputs"],
            "route": {"id": s.get("route_id"), "name": route_name},
            "plan": {k: plan.get(k) for k in ("legs", "stops", "arrival_time", "arrival_pct", "total_drive_min",
                                              "total_charge_min", "problems", "mode", "start_km")} if plan else None,
            "pending_approval": appr_view, "question": s.get("question"), "summary": s.get("summary"),
            "triggers": s.get("last_triggers", []), "replan_log": s["replan_log"],
            "replans_left": T.MAX_REPLANS - s["replan_count"], "flags": s["flags"],
            "drive": {k: d[k] for k in ("scenario", "position_km", "battery_pct", "clock", "status", "step",
                                         "new_events", "completed_stops", "trace", "consumption_factor")} if d else None,
        }
        return clean(copy.deepcopy(out))

    # ------------------------------------------------------------ PRD interface
    def plan_trip(self, inputs: dict) -> dict:
        inputs = {**DEFAULTS, **{k: v for k, v in inputs.items() if v not in (None, "")}}
        if self.state is None or self.state.get("history") or self.state.get("actions"):
            self.state = loop.new_state(inputs, self.llm.name)  # each plan_trip starts a fresh run
        self.state["inputs"] = inputs
        self._record("plan_trip", inputs=inputs)
        q = _missing_question(inputs)
        if q:
            self.state["status"], self.state["question"] = "question", q
            loop.log(self.state, "decision", status="question", via="input_validation", question=q)
        else:
            self.state["inputs"]["battery_pct"] = float(inputs["battery_pct"])
            if self.llm.live:
                quota.consume()
            loop.user_message(self.state, loop.start_message(self.state), kind="start")
            loop.run(self.state, self.llm)
        self._persist()
        return self.view()

    def respond(self, approval_id: str, decision: str) -> dict:
        self._record("respond", approval_id=approval_id, decision=decision)
        loop.respond(self.state, approval_id, decision, self.llm)
        self._persist()
        return self.view()

    def answer(self, text: str, updates: dict | None = None) -> dict:
        """Answer a question from the agent. `updates` can correct inputs, e.g. {"car": "Nexon"}."""
        self._record("answer", text=text, updates=updates)
        s = self.state
        if updates:
            s["inputs"].update(updates)
            if "car" in updates:
                s["car"], s["car_lookup_failed"] = None, False
        q = _missing_question(s["inputs"])
        s["question"] = None
        if q:
            s["status"], s["question"] = "question", q
        else:
            s["status"] = "driving" if s.get("drive") else "planning"
            loop.user_message(s, f"User answer: {text}", kind="answer")
            loop.run(s, self.llm)
        self._persist()
        return self.view()

    def start_drive(self, scenario) -> dict:
        sc = sim.load_scenario(scenario)
        if self.state is None or not self.state.get("plan"):
            self.plan_trip(sc["inputs"])
        self._record("start_drive", scenario=sc)
        if self.state["status"] != "ready":
            self._persist()
            return {**self.view(), "note": "Resolve the pending approval or question before driving."}
        sim.init_drive(self.state, sc)
        self.state["status"] = "driving"
        loop.log(self.state, "drive_start", scenario=sc.get("id"), events=sc.get("events", []))
        self._persist()
        return self.view()

    def step_drive(self) -> dict:
        s = self.state
        if not s or not s.get("drive"):
            raise RuntimeError("start_drive first")
        if s["status"] in ("awaiting_approval", "question", "handed_back", "arrived", "stranded"):
            return {**self.view(), "note": f"Drive paused: {s['status']}"}
        self._record("step_drive")
        d = sim.step(s)
        loop.log(s, "drive_step", step=d["step"], km=d["position_km"], battery_pct=d["battery_pct"],
                 clock=d["clock"], events=d["new_events"])
        if d["status"] in ("arrived", "stranded"):
            s["status"] = d["status"]
            loop.log(s, "decision", status=d["status"], via="simulator")
        else:
            s["checks_fresh"] = False
            events = "; ".join(e["detail"] for e in d["new_events"]) or "no new events"
            loop.user_message(s, f"DRIVE UPDATE step {d['step']}: km {d['position_km']:.0f}, battery "
                                 f"{d['battery_pct']:.0f}%, time {d['clock'][-5:]}. Events: {events}. "
                                 "Re-check the remaining stops.", kind="drive_update")
            loop.run(s, self.llm)
        self._persist()
        return self.view()

    def run_log(self) -> list:
        return clean(copy.deepcopy(self.state["log"])) if self.state else []

    # ------------------------------------------------------------ conveniences
    def run_scenario(self, scenario, auto_approve: bool = True, max_steps: int = 200) -> dict:
        """Drive a scenario to the end, approving every proposal (for tests and recovery runs)."""
        sc = sim.load_scenario(scenario)
        if self.state is None or not self.state.get("plan"):
            self.plan_trip(sc["inputs"])
        for _ in range(10):
            if self.state["status"] == "awaiting_approval" and auto_approve:
                self.respond(self.state["pending_approval"]["id"], "approve")
        v = self.start_drive(sc)
        if self.state["status"] != "driving":
            return v
        for _ in range(max_steps):
            st = self.state["status"]
            if st == "awaiting_approval" and auto_approve:
                v = self.respond(self.state["pending_approval"]["id"], "approve")
                continue
            if st in ("arrived", "stranded", "handed_back", "question", "awaiting_approval"):
                break
            v = self.step_drive()
        return v


def replay(log) -> dict:
    """Re-run a recorded run with no API calls (A8). Returns the new session and whether it matched."""
    if not isinstance(log, dict):
        log = json.loads(Path(log).read_text())
    responses = [{"calls": e["calls"], "raw": e.get("raw"), "text": e.get("text")}
                 for e in log["log"] if e["kind"] == "llm"]
    sess = Session(llm=ReplayLLM(responses), save=False)
    for a in log["actions"]:
        if a["op"] == "plan_trip":
            if sess.state is None:
                sess.state = loop.new_state(a["inputs"], "replay")
                sess.state["run_id"] = log["run_id"]
            sess.plan_trip(a["inputs"])
        elif a["op"] == "respond":
            sess.respond(a["approval_id"], a["decision"])
        elif a["op"] == "answer":
            sess.answer(a["text"], a.get("updates"))
        elif a["op"] == "start_drive":
            sess.start_drive(a["scenario"])
        elif a["op"] == "step_drive":
            sess.step_drive()

    def tool_seq(entries):
        return [(e["name"], json.dumps(e.get("args"), sort_keys=True)) for e in entries if e["kind"] == "tool"]

    matched = tool_seq(log["log"]) == tool_seq(sess.state["log"])
    return {"session": sess, "matched": matched, "final": sess.view()}


# module-level default session, matching the PRD call names
_default: Session | None = None


def _sess() -> Session:
    global _default
    if _default is None:
        _default = Session()
    return _default


def plan_trip(inputs: dict) -> dict:
    global _default
    _default = Session()
    return _default.plan_trip(inputs)


def respond(approval_id: str, decision: str) -> dict:
    return _sess().respond(approval_id, decision)


def start_drive(scenario) -> dict:
    return _sess().start_drive(scenario)


def step_drive() -> dict:
    return _sess().step_drive()


def run_log() -> list:
    return _sess().run_log()
