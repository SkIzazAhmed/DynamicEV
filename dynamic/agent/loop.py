"""The hand-written tool-calling loop (A1) with approval pauses (A4) and a JSON run log (A8)."""
from __future__ import annotations

import copy
import json
import time
import uuid
from datetime import datetime

from . import tools as T
from .filter import clean

MAX_STEPS_PER_TURN = 24
PAUSED = {"awaiting_approval", "question", "ready", "handed_back", "arrived", "stranded"}


def new_state(inputs: dict, llm_name: str) -> dict:
    return {
        "run_id": datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
        "llm": llm_name, "inputs": inputs, "status": "planning",
        "car": None, "car_lookup_failed": False, "routes": None, "traffic": None, "route_id": None,
        "plan": None, "checked_stops": [], "checks_fresh": False, "last_triggers": [],
        "plan_b_attempted": [], "avoid": [], "flags": [], "pending_approval": None, "approvals": [],
        "question": None, "summary": None, "replan_count": 0, "replan_log": [],
        "history": [], "log": [], "actions": [], "world": T.World().to_dict(), "drive": None,
    }


def log(state, kind: str, **data) -> None:
    state["log"].append({"seq": len(state["log"]) + 1, "wall_time": round(time.time(), 3), "kind": kind,
                         **clean(copy.deepcopy(data))})


def user_message(state, text: str, **meta) -> None:
    state["history"].append({"role": "user", "text": text, **meta})
    log(state, "user_message", text=text, message_kind=meta.get("kind"), **{k: v for k, v in meta.items() if k != "kind"})


def run(state, llm) -> dict:
    """Run model-chosen steps until the agent pauses (approval, question, finish, hand-back)."""
    if state["status"] in ("ready", "driving"):
        state["status"] = "driving" if state.get("drive") else "planning"
    for _ in range(MAX_STEPS_PER_TURN):
        resp = llm.next(state)
        calls = resp["calls"][:1]
        state["history"].append({"role": "model", "calls": calls, "raw": resp.get("raw"), "text": resp.get("text")})
        log(state, "llm", backend=llm.name, calls=calls, text=resp.get("text"), raw=resp.get("raw"))
        results = []
        for c in calls:
            before = state["status"]
            out = clean(T.execute(state, c["name"], c.get("args") or {}))
            results.append({"name": c["name"], "id": c.get("id"), "response": out})
            log(state, "tool", name=c["name"], args=c.get("args"), result=out)
            if state["status"] != before:
                log(state, "decision", status=state["status"], via=c["name"])
        state["history"].append({"role": "tool", "results": results})
        if state["status"] in PAUSED or (state["status"] == "driving" and calls and calls[0]["name"] == "finish"
                                         and results[0]["response"].get("ok")):
            break
    else:
        state["status"] = "handed_back"
        state["summary"] = (f"Stopped after {MAX_STEPS_PER_TURN} steps without settling the plan. "
                            "Handing back with the current plan and checks.")
        log(state, "decision", status="handed_back", via="step_limit")
    return state


def respond(state, approval_id: str, decision: str, llm) -> dict:
    appr = state.get("pending_approval")
    if not appr or appr["id"] != approval_id:
        raise ValueError(f"no pending approval with id {approval_id}")
    decision = decision.lower()
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")
    appr = {**appr, "decision": decision, "decided_at": T.context(state)["clock"]}
    state["approvals"].append({k: v for k, v in appr.items() if k != "proposal"})
    state["pending_approval"] = None
    state["status"] = "driving" if state.get("drive") else "planning"
    log(state, "approval", id=approval_id, type=appr["type"], decision=decision)
    if decision == "approve":
        state["plan"] = appr["proposal"]
        T._mark_plan_changed(state)
        user_message(state, f"User APPROVED {appr['type']} ({approval_id}). Re-check the updated plan.",
                     kind="approval", decision="approve", approval_type=appr["type"])
    else:
        user_message(state, f"User REJECTED {appr['type']} ({approval_id}). Offer an alternative or stop.",
                     kind="approval", decision="reject", approval_type=appr["type"])
    return run(state, llm)


def start_message(state) -> str:
    i = state["inputs"]
    return ("Plan this trip. Inputs: " + json.dumps(i) +
            ". Use the tools; do not invent numbers.")
