"""The calls Raaj's frontend uses (Frontend PRD interface).

    app = DynAmic(core=MockCore(), model=FakeModel())
    r = app.plan_trip(inputs)                 # {"type": "plan" | "approval" | "question" | "handed_back", ...}
    r = app.respond(r["approval_id"], "approve")
    r = app.answer(r["question_id"], "Tata Nexon EV 45")
    app.run_log()

For Streamlit: keep app.state in st.session_state and rebuild with
DynAmic.from_state(state, core, model) on each rerun. The state is plain JSON.
Driving:
    d = app.start_drive("scenarios/offline_hassan.json")   # needs a finished plan
    d = app.step_drive()      # {"type": "drive", position_km, charge_pct, time, new_events, pending, ...}
    # if d["pending"] is an approval, the car waits until app.respond(...); respond then returns drive state
"""
import copy
import json

from .agent import Agent, new_state
from .models import ReplayCore, ReplayModel
from .simulator import Simulator

REQUIRED = ("car", "battery_pct", "origin", "destination", "depart_time")


class DynAmic:
    def __init__(self, core, model, state=None):
        self.core, self.model, self.state = core, model, state

    @classmethod
    def from_state(cls, state, core, model):
        return cls(core, model, state)

    def plan_trip(self, inputs):
        inputs = {k: inputs.get(k) for k in REQUIRED} | {k: v for k, v in inputs.items() if k not in REQUIRED}
        self.state = new_state(inputs)
        return self._agent().run()

    def _agent(self):
        return Agent(self.state, self.core, self.model, replay_core=getattr(self, "replay_core", None))

    def _wrap(self, agent, res):
        return Simulator(agent).state() if self.state.get("drive") else res

    def respond(self, approval_id, decision):
        ag = self._agent()
        return self._wrap(ag, ag.respond(approval_id, decision))

    def answer(self, question_id, text):
        ag = self._agent()
        return self._wrap(ag, ag.answer(question_id, text))

    def start_drive(self, scenario):
        return Simulator(self._agent()).start(scenario)

    def step_drive(self):
        return Simulator(self._agent()).step()

    def drive(self, auto=None, max_steps=200):
        """Step to the end. auto: 'approve' or 'reject' to answer approvals; None stops at the first one."""
        d = self.step_drive()
        for _ in range(max_steps):
            if d["finished"]:
                break
            if d["pending"]:
                if auto is None or d["pending"]["type"] != "approval":
                    break
                d = self.respond(d["pending"]["approval_id"], auto)
                continue
            d = self.step_drive()
        return d

    def current(self):
        return self._wrap(self._agent(), self._agent().response())

    def run_log(self):
        return copy.deepcopy(self.state["log"]) if self.state else []

    def save_log(self, path):
        with open(path, "w") as f:
            json.dump({"inputs": self.state["inputs"], "log": self.state["log"]}, f, indent=1)


def replay(saved):
    """A8: reproduce a run from its log with no API and no core calls.
    Decisions, answers and drive steps recorded in the log are fed back in order."""
    log = saved["log"]
    app = DynAmic(core=None, model=ReplayModel(log))
    app.replay_core = ReplayCore(log)
    res = app.plan_trip(saved["inputs"])
    for e in log:
        if e["kind"] == "decision":
            res = app.respond(e["approval_id"], e["decision"])
        elif e["kind"] == "answer":
            res = app.answer(e["question_id"], e["text"])
        elif e["kind"] == "drive_start":
            res = app.start_drive(e["scenario"])
        elif e["kind"] == "drive_step":
            res = app.step_drive()
    return app, res
