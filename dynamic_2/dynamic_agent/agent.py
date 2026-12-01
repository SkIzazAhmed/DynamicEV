"""Hand-written tool-calling loop (A1) with check step (A2), Plan B switching (A3),
approval gates (A4), stop-and-ask (A5), re-plan limit (A6), output filter (A7)
and run log (A8).

The model only decides which tool to call next. Every number comes from the core.
The model can never change the plan directly: switches and route changes go
through propose_* tools, which pause the loop until respond() is called.

All agent state lives in one JSON-serialisable dict (AgentState.data), so a
Streamlit app can keep it in session_state between reruns.
"""
import copy
import inspect
import json

from .checks import check_plan, filter_output, filter_text

MAX_REPLANS = 5
MAX_MODEL_TURNS = 80

SYSTEM_PROMPT = """You are DynAmic, a trip-planning agent for EV drives from Bengaluru to Mangaluru.
You decide which tool to call next. You never compute a range, a reserve, a charge level or a score
yourself; every number comes from a tool. Work step by step:
1. get_vehicle for the car. If it fails, call ask_user. Never guess a car, battery level or time.
2. get_route, then plan_stops once to get the first plan.
3. For every stop, get_charger_status for the primary and the Plan B charger, then score_reliability
   for the primary and score_night_confidence for the stop.
4. check_plan. If it returns triggers, deal with each one: if the stop has a Plan B charger that is not
   offline, call propose_plan_b; otherwise call propose_replan excluding the failed charger. These pause
   for the user's approval. If the user rejects a Plan B, offer propose_replan instead. If the user rejects
   a re-plan, call finish and say which stop is flagged.
5. After any approved change, check the new stops again (steps 3 and 4).
6. When check_plan passes, call finish with a short summary for the driver that gives each score's reasons.
Never describe a stop or route with the word "safe" or any word built on it."""

TOOLS = [
    {"name": "get_vehicle", "description": "Look up the car and battery variant.",
     "parameters": {"type": "object", "properties": {"car": {"type": "string"}}, "required": ["car"]}},
    {"name": "get_route", "description": "Get the route and per-leg traffic for the trip.",
     "parameters": {"type": "object", "properties": {"origin": {"type": "string"}, "destination": {"type": "string"},
                                                     "depart_time": {"type": "string", "description": "ISO datetime"}},
                    "required": ["origin", "destination", "depart_time"]}},
    {"name": "plan_stops", "description": "Compute the first charging-stop plan. Only once per trip; later changes go through propose_plan_b or propose_replan.",
     "parameters": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["fastest", "night"]}}, "required": ["mode"]}},
    {"name": "get_charger_status", "description": "Simulated live status of a charger.",
     "parameters": {"type": "object", "properties": {"charger_id": {"type": "string"}}, "required": ["charger_id"]}},
    {"name": "score_reliability", "description": "Reliability score (value, reasons, unknowns) for a charger. Fetch its status first.",
     "parameters": {"type": "object", "properties": {"charger_id": {"type": "string"}}, "required": ["charger_id"]}},
    {"name": "score_night_confidence", "description": "Night confidence score for a stop's primary charger at its arrival time.",
     "parameters": {"type": "object", "properties": {"stop_index": {"type": "integer"}}, "required": ["stop_index"]}},
    {"name": "check_plan", "description": "Check the current plan. Returns triggers (offline charger, low reliability, reserve breach, arrival shift) or passes.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "propose_plan_b", "description": "Ask the user to approve switching a stop to its prepared Plan B charger. Pauses until they answer.",
     "parameters": {"type": "object", "properties": {"stop_index": {"type": "integer"}, "reason": {"type": "string"}},
                    "required": ["stop_index", "reason"]}},
    {"name": "propose_replan", "description": "Ask the user to approve re-planning the remaining stops without the given chargers. Pauses until they answer.",
     "parameters": {"type": "object", "properties": {"exclude_charger_ids": {"type": "array", "items": {"type": "string"}},
                                                     "reason": {"type": "string"}},
                    "required": ["exclude_charger_ids", "reason"]}},
    {"name": "ask_user", "description": "Ask the user a question when data is missing or unknown. Pauses until they answer.",
     "parameters": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}},
    {"name": "finish", "description": "Return the plan to the user with a short summary.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


def new_state(inputs):
    return {
        "inputs": dict(inputs), "phase": "running", "car": None, "route": None, "plan": None, "baseline": None,
        "excluded": [], "pins": {}, "status": {}, "reliability": {}, "night": {},
        "checked_since_change": False, "last_triggers": None, "rejected": [],
        "replans": 0, "replan_log": [], "pending": None, "counter": 0, "turns": 0,
        "summary": None, "handback_reason": None, "drive": None, "acknowledged": [],
        "history": [{"role": "user", "text": "Plan this trip. Inputs: " + json.dumps(inputs)}],
        "log": [],
    }


class Agent:
    """Runs the loop on a state dict. core: MockCore or the real core. model: Fake/Replay/Gemini.
    replay_core: a ReplayCore that returns recorded core results instead of calling the core."""

    def __init__(self, state, core, model, replay_core=None):
        self.s, self.core, self.model, self.replay_core = state, core, model, replay_core

    # ------------------------------------------------------------ logging and core access
    def _log(self, kind, **kw):
        self.s["log"].append(copy.deepcopy({"step": len(self.s["log"]) + 1, "kind": kind, **kw}))

    def _core(self, name, *args, **kw):
        if self.replay_core is not None:
            res = copy.deepcopy(self.replay_core.next(name))
        else:
            res = copy.deepcopy(getattr(self.core, name)(*args, **kw))
        self._log("core", name=name, result=copy.deepcopy(res))   # the log keeps its own copy
        return res

    def _next_id(self, prefix):
        self.s["counter"] += 1
        return f"{prefix}-{self.s['counter']}"

    # ------------------------------------------------------------ public loop
    def run(self):
        s = self.s
        while s["phase"] == "running":
            if s["turns"] >= MAX_MODEL_TURNS:
                self._hand_back(f"stopped after {MAX_MODEL_TURNS} model turns without finishing")
                break
            s["turns"] += 1
            out = self.model.generate(SYSTEM_PROMPT, s["history"], TOOLS)
            self._log("model", text=out.get("text"), calls=out.get("calls", []))
            s["history"].append({"role": "model", "text": out.get("text"), "calls": out.get("calls", [])})
            calls = out.get("calls") or []
            if not calls:
                s["history"].append({"role": "user", "text": "Call a tool. Use finish to return the plan."})
                continue
            results = []
            for i, call in enumerate(calls):
                if s["phase"] != "running":
                    results.append({"name": call["name"], "response": {"error": "not run: waiting for the user"}})
                    continue
                res = self._dispatch(call)
                self._log("tool", name=call["name"], args=call.get("args", {}), result=res)
                results.append({"name": call["name"], "response": res})
                if s["phase"] in ("awaiting_approval", "awaiting_answer"):
                    s["pending"]["result_slot"] = i
            if s["phase"] in ("awaiting_approval", "awaiting_answer"):
                s["pending"]["partial_results"] = results
            else:
                s["history"].append({"role": "tool", "results": results})
        return self.response()

    def respond(self, approval_id, decision):
        """A4: resume after the user approves or rejects a pending change."""
        s, p = self.s, self.s["pending"]
        if s["phase"] != "awaiting_approval" or not p or p["approval_id"] != approval_id:
            raise ValueError(f"no pending approval {approval_id!r}")
        decision = str(decision).lower()
        if decision not in ("approve", "approved", "reject", "rejected"):
            raise ValueError("decision must be 'approve' or 'reject'")
        approved = decision.startswith("approve")
        self._log("decision", approval_id=approval_id, decision="approve" if approved else "reject")
        if approved:
            s["plan"], s["baseline"] = p["preview"], copy.deepcopy(p["preview"])
            s["excluded"], s["pins"] = p["excluded"], p["pins"]
            s["replans"] += 1
            s["replan_log"].append({"n": s["replans"], "trigger": p["trigger"], "change": p["change"],
                                    "at": p.get("at", "planning")})
            s["status"], s["reliability"], s["night"] = {}, {}, {}
            s["checked_since_change"], s["last_triggers"] = False, None
            res = {"decision": "approved", "plan": self._plan_brief(s["plan"]),
                   "next": "check the status and scores of the new stops, then check_plan"}
        else:
            s["rejected"].append({"kind": p["kind"], "stop_index": p["trigger"].get("stop_index"), "type": p["trigger"]["type"],
                                  "charger_id": p["trigger"].get("charger_id"), "excluded": p["excluded"]})
            if p["kind"] == "replan":   # the driver chose to carry on: stop raising this trigger
                s["acknowledged"].append([p["trigger"]["type"], p["trigger"].get("charger_id")])
            res = {"decision": "rejected",
                   "next": ("offer propose_replan instead" if p["kind"] == "plan_b"
                            else "call finish and say which stop is flagged")}
        self._resume(res)
        return self.run()

    def answer(self, question_id, text):
        """A5: resume after the user answers a question."""
        s, p = self.s, self.s["pending"]
        if s["phase"] != "awaiting_answer" or not p or p["question_id"] != question_id:
            raise ValueError(f"no pending question {question_id!r}")
        self._log("answer", question_id=question_id, text=text)
        self._resume({"answer": text})
        return self.run()

    def _resume(self, res):
        s, p = self.s, self.s["pending"]
        results = p["partial_results"]
        results[p["result_slot"]]["response"] = res
        self._log("tool_result", name=results[p["result_slot"]]["name"], result=res)
        s["history"].append({"role": "tool", "results": results})
        s["pending"], s["phase"] = None, "running"

    # ------------------------------------------------------------ tools
    def _dispatch(self, call):
        fn = getattr(self, "_t_" + call["name"], None)
        if fn is None:
            return {"error": f"unknown tool {call['name']}"}
        args = call.get("args") or {}
        try:
            inspect.signature(fn).bind(**args)   # only argument mistakes go back to the model
        except TypeError as e:
            return {"error": f"bad arguments: {e}"}
        return fn(**args)

    def _t_get_vehicle(self, car):
        r = self._core("vehicle_spec", car)
        if r["ok"]:
            self.s["car"] = r["data"]
        return r

    def _t_get_route(self, origin, destination, depart_time):
        r = self._core("routing", origin, destination, depart_time)
        if r["ok"]:
            self.s["route"] = r["data"]
        return r

    def _t_plan_stops(self, mode="fastest"):
        s = self.s
        if s["plan"] is not None:
            return {"error": "a plan already exists; changes need propose_plan_b or propose_replan"}
        missing = [k for k in ("car", "route") if not s[k]]
        battery = s["inputs"].get("battery_pct")
        if battery is None:
            missing.append("battery_pct")
        if missing:
            return {"error": f"missing {', '.join(missing)}; get it first or ask the user"}
        r = self._core("plan_stops", s["car"], battery, s["route"], s["route"]["depart_time"], mode)
        if r["ok"]:
            s["plan"], s["baseline"] = r["data"], copy.deepcopy(r["data"])
            s["checked_since_change"] = False
            return {"ok": True, "data": self._plan_brief(r["data"]), "unknown": r["unknown"], "error": None}
        return r

    def _t_get_charger_status(self, charger_id):
        r = self._core("charger_status", charger_id)
        self.s["status"][charger_id] = r["data"]["status"] if r["ok"] else None
        return r

    def _t_score_reliability(self, charger_id):
        if charger_id not in self.s["status"]:
            return {"error": f"fetch the status of {charger_id} first"}
        reviews = self._core("reviews", charger_id)
        r = self._core("score_reliability", {"charger_id": charger_id}, self.s["status"][charger_id],
                       reviews["data"] if reviews["ok"] else [])
        if r["ok"]:
            self.s["reliability"][charger_id] = r["data"]
        return r

    def _t_score_night_confidence(self, stop_index):
        stop = self._stop(stop_index)
        if stop is None:
            return {"error": f"no stop {stop_index}"}
        place = self._core("place_data", stop["primary"]["charger_id"])
        r = self._core("score_night_confidence", place["data"] if place["ok"] else {}, stop["arrival_time"])
        if r["ok"]:
            self.s["night"][stop["primary"]["charger_id"]] = r["data"]
        return r

    def _t_check_plan(self):
        s = self.s
        if not s["plan"]:
            return {"error": "no plan yet"}
        missing = [st["primary"]["charger_id"] for st in s["plan"]["stops"] if st["primary"]["charger_id"] not in s["status"]]
        if missing:
            return {"error": f"fetch status first for: {', '.join(missing)}"}
        info = {st["index"]: {"status": s["status"].get(st["primary"]["charger_id"]),
                              "reliability": (s["reliability"].get(st["primary"]["charger_id"]) or {}).get("value")}
                for st in s["plan"]["stops"]}
        trig = check_plan(s["plan"], info, None)
        for t in trig:
            if t.get("plan_b") and s["status"].get(t["plan_b"]) == "offline":
                t["plan_b_status"] = "offline"
        s["checked_since_change"], s["last_triggers"] = True, trig
        return {"passed": not trig, "triggers": trig}

    def _t_propose_plan_b(self, stop_index, reason):
        s = self.s
        stop = self._stop(stop_index)
        if stop is None:
            return {"error": f"no stop {stop_index}"}
        trig = self._trigger_for(stop_index)
        if trig is None:
            return {"error": "no open trigger for this stop; run check_plan first"}
        pb = stop.get("plan_b")
        if not pb:
            # A3: no backup prepared -> say so and flag the stop
            return {"error": f"stop {stop_index} has no Plan B ({stop.get('plan_b_note')}); flag it or use propose_replan"}
        if s["status"].get(pb["charger_id"]) == "offline":
            return {"error": f"Plan B {pb['charger_id']} is also offline; use propose_replan"}
        if any(r["kind"] == "plan_b" and r["charger_id"] == trig["charger_id"] for r in s["rejected"]):
            return {"error": "the user already rejected this Plan B; use propose_replan or finish"}
        excluded = sorted(set(s["excluded"]) | {stop["primary"]["charger_id"]})
        pins = {**s["pins"], str(stop_index): pb["charger_id"]}
        change = {"stop_index": stop_index, "from": stop["primary"]["charger_id"], "to": pb["charger_id"],
                  "description": f"Stop {stop_index + 1}: switch from {stop['primary']['name']} to Plan B {pb['name']}, "
                                 f"then re-plan the remaining stops"}
        return self._propose("plan_b", trig, change, excluded, pins, reason)

    def _t_propose_replan(self, exclude_charger_ids, reason):
        s = self.s
        if not s["plan"]:
            return {"error": "no plan yet"}
        excluded = sorted(set(s["excluded"]) | set(exclude_charger_ids or []))
        new = set(exclude_charger_ids or [])
        trig = next((t for t in (s["last_triggers"] or []) if t["charger_id"] in new), None)
        if trig is None and not new:   # arrival shift or reserve breach: re-plan without excluding anything
            trig = next((t for t in (s["last_triggers"] or []) if t["type"] in ("arrival_shift", "reserve_breach")), None)
        if trig is None:
            return {"error": "no open trigger for these chargers; run check_plan first"}
        if any(r["kind"] == "replan" and set(r["excluded"]) == set(excluded) and r["type"] == trig["type"]
               and r["stop_index"] == trig["stop_index"] for r in s["rejected"]):
            return {"error": "the user already rejected this re-plan; call finish and flag the stop"}
        pins = {k: v for k, v in s["pins"].items() if v not in excluded}
        known_offline = sorted(c for c, v in s["status"].items() if v == "offline")
        excluded = sorted(set(excluded) | set(known_offline))
        pins = {k: v for k, v in pins.items() if v not in excluded}
        where = "the remaining stops from here" if s["drive"] else "the trip"
        change = {"stop_index": trig["stop_index"], "from": trig["charger_id"], "to": None,
                  "description": (f"Re-plan {where} without {', '.join(excluded)}" if excluded
                                  else f"Re-plan {where} ({trig['detail']})")}
        return self._propose("replan", trig, change, excluded, pins, reason)

    def _propose(self, kind, trig, change, excluded, pins, reason):
        s = self.s
        if s["replans"] >= MAX_REPLANS:
            self._hand_back(f"reached the limit of {MAX_REPLANS} re-plans; {trig['detail']}")
            return {"error": "re-plan limit reached; handing back to the user"}
        r = self._core("plan_stops", s["car"], *self._plan_origin(), s["plan"]["mode"], exclude=excluded, pins=pins,
                       **self._drive_kw())
        if not r["ok"]:
            if s["drive"] and kind == "replan":
                # mid-drive with nothing reachable ahead: stop the car and tell the driver, don't drive on
                self._hand_back(f"{trig['detail']}; no charger ahead is reachable within reserve from km "
                                f"{s['drive']['pos_km']} at {s['drive']['charge_pct']}%. {self._nearest_behind()}")
                return {"error": "no plan ahead; handed back to the driver"}
            return {"error": f"cannot build that plan: {r['error']}"}
        preview = r["data"]
        if kind == "plan_b":
            got = next((st for st in preview["stops"] if st["index"] == change["stop_index"]), None)
            if not got or got["primary"]["charger_id"] != change["to"]:
                return {"error": "Plan B is not reachable within reserve from the previous stop; use propose_replan"}
        else:
            got = next((st for st in preview["stops"] if st["index"] == change["stop_index"]), None)
            change["to"] = got["primary"]["charger_id"] if got else None
        aid = self._next_id("apr")
        s["pending"] = {"approval_id": aid, "kind": kind, "trigger": trig, "change": change, "reason": filter_text(reason),
                        "excluded": excluded, "pins": pins, "preview": preview,
                        "at": (f"km {s['drive']['pos_km']}, {s['drive']['clock'][11:16]}" if s["drive"] else "planning")}
        s["phase"] = "awaiting_approval"
        self._log("approval_requested", approval_id=aid, proposal=kind, trigger=trig, change=change)
        return {"pending_approval": aid}

    def _t_ask_user(self, question):
        qid = self._next_id("q")
        self.s["pending"] = {"question_id": qid, "question": filter_text(question)}
        self.s["phase"] = "awaiting_answer"
        self._log("question", question_id=qid, question=question)
        return {"pending_question": qid}

    def _t_finish(self, summary):
        s = self.s
        if not s["plan"]:
            return {"error": "no plan to return; ask the user for what is missing"}
        if not s["checked_since_change"]:
            return {"error": "run check_plan on the current plan before finishing"}
        if s["drive"] and not s["drive"]["finished"]:   # finishing with open triggers means carrying on with them flagged
            for t in s["last_triggers"] or []:
                if [t["type"], t["charger_id"]] not in s["acknowledged"]:
                    s["acknowledged"].append([t["type"], t["charger_id"]])
        s["summary"], s["phase"] = filter_text(summary), ("driving" if s["drive"] and not s["drive"]["finished"] else "done")
        self._log("finish", summary=s["summary"])
        return {"ok": True}

    # ------------------------------------------------------------ drive support
    def _plan_origin(self):
        """battery, depart time for a (re-)plan: trip start before the drive, the car's state during it."""
        s, d = self.s, self.s["drive"]
        if d:
            return d["charge_pct"], s["route"], d["clock"]
        return s["inputs"]["battery_pct"], s["route"], s["route"]["depart_time"]

    def _drive_kw(self):
        d = self.s["drive"]
        return {"start_km": d["pos_km"], "factor": d["factor"]} if d else {}

    def _nearest_behind(self):
        d = self.s["drive"]
        found = self._core("charger_search", 0, d["pos_km"])
        behind = [c for c in (found["data"] if found["ok"] else []) if self.s["status"].get(c["charger_id"]) != "offline"]
        if not behind:
            return "No charger behind the car is known to be working."
        c = max(behind, key=lambda c: c["km"])
        return (f"Nearest charger behind: {c['name']} ({c['charger_id']}), {round(d['pos_km'] - c['km'])} km back; "
                f"its status has not been checked.")

    def wake(self, message, triggers):
        """A10: the simulator found triggers on the remaining stops; hand them to the model."""
        s = self.s
        s["last_triggers"], s["checked_since_change"] = triggers, True
        s["history"].append({"role": "user", "text": message})
        s["phase"] = "running"
        self._log("wake", message=message, triggers=triggers)
        return self.run()

    # ------------------------------------------------------------ helpers
    def _stop(self, i):
        if not self.s["plan"]:
            return None
        return next((st for st in self.s["plan"]["stops"] if st["index"] == int(i)), None)

    def _trigger_for(self, i):
        return next((t for t in (self.s["last_triggers"] or []) if t["stop_index"] == int(i)), None)

    def _hand_back(self, reason):
        self.s["phase"], self.s["handback_reason"] = "handed_back", reason
        self._log("hand_back", reason=reason)

    @staticmethod
    def _plan_brief(plan):
        return {"mode": plan["mode"], "arrival_time": plan["arrival_time"], "arrival_pct": plan["arrival_pct"],
                "stops": [{"index": st["index"], "primary": st["primary"]["charger_id"],
                           "plan_b": (st["plan_b"] or {}).get("charger_id"), "arrival_time": st["arrival_time"],
                           "arrival_pct": st["arrival_pct"], "reserve_pct": st["reserve_pct"]} for st in plan["stops"]]}

    def trip_plan(self):
        """The trip-plan fields the UI reads (Frontend PRD)."""
        s = self.s
        if not s["plan"]:
            return None
        plan = copy.deepcopy(s["plan"])
        for st in plan["stops"]:
            st["reliability"] = s["reliability"].get(st["primary"]["charger_id"])
            st["night_confidence"] = s["night"].get(st["primary"]["charger_id"])
            if st["plan_b"]:
                st["plan_b"]["status"] = s["status"].get(st["plan_b"]["charger_id"])
            st["status"] = s["status"].get(st["primary"]["charger_id"])
        flagged = [t for t in (s["last_triggers"] or [])]
        return filter_output({"route_option": (s["route"] or {}).get("option"), "mode": plan["mode"],
                              "legs": plan["legs"], "stops": plan["stops"], "arrival_time": plan["arrival_time"],
                              "arrival_pct": plan["arrival_pct"], "replan_log": s["replan_log"],
                              "flagged": flagged, "summary": s["summary"],
                              "notes": ["Scores express confidence in the available signals, not a guarantee.",
                                        "Charger status is simulated."]})

    def response(self):
        s = self.s
        if s["phase"] == "awaiting_approval":
            p = s["pending"]
            return filter_output({"type": "approval", "approval_id": p["approval_id"], "kind": p["kind"],
                                  "trigger": p["trigger"], "change": p["change"], "reason": p["reason"],
                                  "preview": self._plan_brief(p["preview"])})
        if s["phase"] == "awaiting_answer":
            return {"type": "question", "question_id": s["pending"]["question_id"],
                    "question": s["pending"]["question"]}
        if s["phase"] == "driving" or (s["drive"] and s["phase"] == "done"):
            return {"type": "plan", "plan": self.trip_plan()}
        if s["phase"] == "handed_back":
            return filter_output({"type": "handed_back", "reason": s["handback_reason"], "plan": self.trip_plan()})
        return {"type": "plan", "plan": self.trip_plan()}
