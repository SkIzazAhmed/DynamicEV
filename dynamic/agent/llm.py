"""Model back-ends for the agent loop.

GeminiLLM   live Gemini Flash with function calling (counts against the daily budget)
ScriptedLLM deterministic offline stand-in that follows the same rules as the prompt;
            used for development, tests and demos without an API key
ReplayLLM   replays the model responses recorded in a run log; no API calls

All three return the same thing: a list of tool calls plus optional raw content.
"""
from __future__ import annotations

import json
import os

from .tools import TOOL_SPECS, remaining_stops

SYSTEM_PROMPT = """You are DynAmic, an EV trip-planning agent for the Bengaluru to Mangaluru corridor.
You work only through tools. Each turn, call exactly one tool, chosen from the previous result.

Rules:
- Never compute range, reserve, charge levels, times or scores yourself. Those come from tools.
- Typical order for a new trip: get_vehicle, get_routes, get_traffic_reserve (for the route you pick),
  plan_stops, check_stop for every stop, run_checks, then finish. Pick the route with the shortest
  estimated drive time unless a tool result gives you a reason not to.
- If get_vehicle fails, or required data is missing, or run_checks reports low_confidence, call ask_user.
  Never guess a value.
- When run_checks returns triggers, handle the first one: for charger_offline, charger_occupied or
  low_score call propose_plan_b for that stop (if you already tried Plan B for it, call replan_remaining);
  for reserve_breached, arrival_shifted or closed_on_arrival call replan_remaining.
- propose_plan_b and replan_remaining pause for the user's approval. After an approval, call run_checks again.
  If the user rejects a Plan B, offer an alternative with replan_remaining. If the user rejects a re-plan,
  call ask_user explaining the open issue and asking how to proceed.
- During a drive you receive DRIVE UPDATE messages. Call run_checks, handle any trigger, otherwise finish.
- finish only after run_checks shows no triggers. The summary must be short, mention the stops, and give
  at least one reason for any score you mention. Never use the word "safe" or any form of it.
"""


class LLMResponse(dict):
    """{"calls": [{"name", "args", "id"}], "text": str|None, "raw": str|None}"""


# ------------------------------------------------------------------ scripted
class ScriptedLLM:
    name = "scripted"
    live = False

    def next(self, state) -> LLMResponse:
        call = self._decide(state)
        return LLMResponse(calls=[{"name": call[0], "args": call[1], "id": None}], text=None, raw=None)

    @staticmethod
    def _since_last_user(state):
        hist = state["history"]
        idx = max((i for i, h in enumerate(hist) if h["role"] == "user"), default=-1)
        last_user = hist[idx] if idx >= 0 else None
        names = [c["name"] for h in hist[idx + 1:] if h["role"] == "model" for c in h["calls"]]
        return last_user, names

    def _decide(self, state):
        last_user, since = self._since_last_user(state)
        if last_user and last_user.get("kind") == "approval" and last_user.get("decision") == "reject" and not since:
            if last_user.get("approval_type") == "switch_charger":
                return "replan_remaining", {"reason": "Plan B rejected by user; looking for another option"}
            issue = "; ".join(str(t.get("detail")) for t in state.get("last_triggers", [])) or "the open issue"
            return "ask_user", {"question": f"You rejected the re-plan. Open issue: {issue}. "
                                            "Should I keep the current plan, or stop here so you can decide?"}
        if not state.get("car"):
            if state.get("car_lookup_failed"):
                return "ask_user", {"question": f"I have no data for '{state['inputs']['car']}'. "
                                                "Which car are you driving? Supported: Tata Nexon EV (Long Range), Mahindra BE 6 (79 kWh)."}
            return "get_vehicle", {"car": state["inputs"]["car"]}
        if not state.get("routes"):
            return "get_routes", {}
        best = min(state["routes"], key=lambda r: r["est_drive_min"])["route_id"]
        if not state.get("traffic"):
            return "get_traffic_reserve", {"route_id": best}
        if not state.get("plan"):
            return "plan_stops", {"route_id": state["traffic"]["route_id"]}
        if not state.get("drive"):
            for i, s in remaining_stops(state):
                if s["charger_id"] not in state["checked_stops"]:
                    return "check_stop", {"stop_index": i}
        if not state.get("checks_fresh"):
            return "run_checks", {}
        trig = (state.get("last_triggers") or [None])[0]
        if trig is None:
            return "finish", {"summary": _summary(state)}
        t = trig["type"]
        if t in ("charger_offline", "charger_occupied", "low_score"):
            if trig["charger_id"] in state["plan_b_attempted"]:
                return "replan_remaining", {"reason": f"{trig['type']}: {trig['detail']} (Plan B unavailable)"}
            return "propose_plan_b", {"stop_index": trig["stop_index"], "reason": f"{t}: {trig['detail']}"}
        if t == "low_confidence":
            return "ask_user", {"question": f"{trig['detail']}. Do you want to keep this stop anyway, or should I re-plan around it?"}
        return "replan_remaining", {"reason": f"{t}: {trig['detail']}"}


def _summary(state) -> str:
    plan = state["plan"]
    from .tools import remaining_stops as rs
    parts = []
    for _, s in rs(state):
        rel = s.get("reliability", {})
        parts.append(f"{s['name']} at km {s['km']} (arrive {s['arrival_time'][-5:]} at {s['arrival_pct']:.0f}%, "
                     f"charge to {s['target_pct']}% in {s['charge_min']} min; reliability {rel.get('value')} "
                     f"because {', '.join(rel.get('reasons', [])[:2])})")
    head = "Drive check passed." if state.get("drive") else "Plan ready."
    stops = "; ".join(parts) if parts else "No further charging stops needed"
    arr = state.get("predicted_arrival") or {}
    t, pct = arr.get("time") or plan.get("arrival_time", ""), arr.get("pct", plan.get("arrival_pct", 0))
    return f"{head} {stops}. Arrival {t[-5:]} at about {pct:.0f}%."


# ------------------------------------------------------------------ replay
class ReplayLLM:
    name = "replay"
    live = False

    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.i = 0

    def next(self, state) -> LLMResponse:
        if self.i >= len(self.responses):
            raise RuntimeError("replay log exhausted: the run diverged from the recording")
        r = self.responses[self.i]
        self.i += 1
        return LLMResponse(calls=r["calls"], text=r.get("text"), raw=r.get("raw"))


# ------------------------------------------------------------------ gemini
class GeminiLLM:
    name = "gemini"
    live = True

    def __init__(self, api_key: str | None = None, model: str | None = None):
        from google import genai  # imported lazily so offline use needs no SDK
        from google.genai import types
        self.types = types
        key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        self.client = genai.Client(api_key=key)
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-flash-latest")
        decls = [types.FunctionDeclaration(name=t["name"], description=t["description"],
                                           parameters=types.Schema(**t["parameters"]) if t["parameters"].get("properties")
                                           else None)
                 for t in TOOL_SPECS]
        cfg = dict(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=decls)],
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        temp = os.getenv("GEMINI_TEMPERATURE")
        if temp:  # newer Gemini models deprecate sampling params; only send when asked
            cfg["temperature"] = float(temp)
        self.config = types.GenerateContentConfig(**cfg)

    def _contents(self, state):
        t = self.types
        contents = []

        def add(role, parts):
            if contents and contents[-1].role == role:
                contents[-1].parts.extend(parts)
            else:
                contents.append(t.Content(role=role, parts=list(parts)))

        for h in state["history"]:
            if h["role"] == "user":
                add("user", [t.Part(text=h["text"])])
            elif h["role"] == "model":
                if h.get("raw"):
                    c = t.Content.model_validate_json(h["raw"])
                    add("model", c.parts or [])
                else:
                    add("model", [t.Part(function_call=t.FunctionCall(name=c["name"], args=c["args"], id=c.get("id")))
                                  for c in h["calls"]])
            elif h["role"] == "tool":
                add("user", [t.Part(function_response=t.FunctionResponse(name=r["name"], id=r.get("id"),
                                                                       response={"result": r["response"]}))
                             for r in h["results"]])
        return contents

    def next(self, state) -> LLMResponse:
        resp = self.client.models.generate_content(model=self.model, contents=self._contents(state), config=self.config)
        cand = resp.candidates[0].content if resp.candidates else None
        calls = [{"name": fc.name, "args": dict(fc.args or {}), "id": fc.id} for fc in (resp.function_calls or [])]
        text = None
        if cand and cand.parts:
            text = " ".join(p.text for p in cand.parts if getattr(p, "text", None)) or None
        if not calls:
            # the model answered in text; treat it as a finish attempt so the guard can respond
            calls = [{"name": "finish", "args": {"summary": text or ""}, "id": None}]
        raw = cand.model_dump_json(exclude_none=True) if cand else None
        return LLMResponse(calls=calls[:1], text=text, raw=raw if len(calls) == 1 else None)


def make_llm(mode: str | None = None, replay_responses: list | None = None):
    mode = (mode or os.getenv("DYNAMIC_LLM", "scripted")).lower()
    if mode == "replay":
        return ReplayLLM(replay_responses or [])
    if mode == "gemini":
        return GeminiLLM()
    return ScriptedLLM()


def dumps(obj) -> str:
    return json.dumps(obj, default=str)
