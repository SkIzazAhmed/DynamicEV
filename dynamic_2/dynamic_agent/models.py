"""Model back-ends for the loop. Each has generate(system, history, tools) -> {"text", "calls"}.

FakeModel   rule-based stand-in for offline tests. Not an LLM: it does NOT meet A1's
            "order the model chose" criterion; only GeminiModel does.
ReplayModel returns the model outputs recorded in a run log (A8), no API calls.
GeminiModel live Gemini Flash via google-genai, with automatic function calling off
            so this loop, not the SDK, runs the tools.
"""
import base64
import json
import os
from collections import defaultdict, deque


# ======================================================================== Fake
class FakeModel:
    """Derives everything from the history, so it survives a save/restore of the state."""

    def generate(self, system, history, tools):
        k = self._read(history)
        call = self._decide(k)
        return {"text": None, "calls": [{"name": call[0], "args": call[1]}]}

    @staticmethod
    def _read(history):
        inputs = json.loads(history[0]["text"].split("Inputs: ", 1)[1])
        k = {"inputs": inputs, "vehicle": None, "vehicle_fails": 0, "asked": [], "answers": [], "route": None,
             "plan": None, "plan_failed": False, "status": {}, "rel": set(), "night": set(), "check": None,
             "rejected": [], "impossible": []}
        pending_calls = []
        for h in history:
            if h["role"] == "model":
                pending_calls = h.get("calls") or []
            if h["role"] == "user" and h["text"].startswith("Drive update") and "DATA: " in h["text"]:
                data = json.loads(h["text"].split("DATA: ", 1)[1])
                k["plan"], k["check"] = data["plan"], {"passed": False, "triggers": data["triggers"]}
                k["status"].update(data["status"])
                continue
            if h["role"] != "tool":
                continue
            for call, res in zip(pending_calls, h["results"]):
                n, a, r = call["name"], call.get("args", {}), res["response"]
                if n == "get_vehicle":
                    if r.get("ok"):
                        k["vehicle"] = r["data"]
                    else:
                        k["vehicle_fails"] += 1
                elif n == "ask_user" and "answer" in r:
                    k["asked"].append(a["question"]); k["answers"].append(r["answer"])
                elif n == "get_route" and r.get("ok"):
                    k["route"] = r["data"]
                elif n == "plan_stops":
                    if r.get("ok"):
                        k["plan"], k["status"], k["rel"], k["night"], k["check"] = r["data"], {}, set(), set(), None
                    else:
                        k["plan_failed"] = True
                elif n == "get_charger_status" and r.get("ok"):
                    k["status"][a["charger_id"]] = r["data"]["status"]
                elif n == "get_charger_status":
                    k["status"][a["charger_id"]] = None
                elif n == "score_reliability":
                    k["rel"].add(a["charger_id"])
                elif n == "score_night_confidence" and k["plan"]:
                    st = next((x for x in k["plan"]["stops"] if x["index"] == a["stop_index"]), None)
                    if st:
                        k["night"].add(st["primary"])
                elif n == "check_plan" and "passed" in r:
                    k["check"] = r
                elif n in ("propose_plan_b", "propose_replan") and r.get("decision") == "approved":
                    k["plan"], k["status"], k["rel"], k["night"], k["check"] = r["plan"], {}, set(), set(), None
                elif n in ("propose_plan_b", "propose_replan") and r.get("decision") == "rejected":
                    k["rejected"].append((n, a))
                elif n in ("propose_plan_b", "propose_replan") and "error" in r:
                    k["rejected"].append((n, a))   # treat a refused proposal like a dead end
                    k["impossible"].append((n, a))
        return k

    @staticmethod
    def _decide(k):
        inp = k["inputs"]
        if k["vehicle"] is None:
            if k["vehicle_fails"] > len(k["answers"]):
                return ("ask_user", {"question": f"I don't have specs for {inp.get('car')!r}. Which car and battery "
                                                 "variant is it (Tata Nexon EV 30/45 kWh or Mahindra BE 6 59/79 kWh)?"})
            return ("get_vehicle", {"car": k["answers"][-1] if k["answers"] else inp.get("car")})
        if inp.get("battery_pct") is None:
            return ("ask_user", {"question": "What is the current battery percentage?"})
        if k["route"] is None:
            return ("get_route", {"origin": inp["origin"], "destination": inp["destination"],
                                  "depart_time": inp["depart_time"]})
        if k["plan"] is None:
            if k["plan_failed"]:
                return ("finish", {"summary": "No plan could be built within reserve from this battery level."})
            return ("plan_stops", {"mode": inp.get("mode", "fastest")})
        for st in k["plan"]["stops"]:
            for cid in (st["primary"], st["plan_b"]):
                if cid and cid not in k["status"]:
                    return ("get_charger_status", {"charger_id": cid})
        for st in k["plan"]["stops"]:
            if st["primary"] not in k["rel"]:
                return ("score_reliability", {"charger_id": st["primary"]})
            if st["primary"] not in k["night"]:
                return ("score_night_confidence", {"stop_index": st["index"]})
        if k["check"] is None:
            return ("check_plan", {})
        if not k["check"]["passed"]:
            t = k["check"]["triggers"][0]
            if t["type"] in ("arrival_shift", "reserve_breach") and not t.get("plan_b"):
                if any(n == "propose_replan" and a.get("reason") == t["detail"] for n, a in k["rejected"]):
                    none = any(n == "propose_replan" and a.get("reason") == t["detail"] for n, a in k["impossible"])
                    return ("finish", {"summary": f"Carrying on as planned; flagged: {t['detail']}."
                                                  + (" No alternative plan could be built." if none else "")})
                return ("propose_replan", {"exclude_charger_ids": [], "reason": t["detail"]})
            tried_b = any(n == "propose_plan_b" and a["stop_index"] == t["stop_index"] for n, a in k["rejected"])
            tried_re = any(n == "propose_replan" and t["charger_id"] in a["exclude_charger_ids"] for n, a in k["rejected"])
            if tried_re:
                none = any(n == "propose_replan" and t["charger_id"] in a["exclude_charger_ids"] for n, a in k["impossible"])
                why = ("No alternative plan could be built within reserve" if none
                       else "You declined the alternatives")
                return ("finish", {"summary": f"Plan returned with stop {t['stop_index'] + 1} flagged: {t['detail']}. "
                                              f"{why}, so check this stop before you leave."})
            pb = t.get("plan_b")
            if pb and k["status"].get(pb) != "offline" and not tried_b:
                return ("propose_plan_b", {"stop_index": t["stop_index"], "reason": t["detail"]})
            return ("propose_replan", {"exclude_charger_ids": [t["charger_id"]], "reason": t["detail"]})
        stops = ", ".join(f"{s['primary']} at {s['arrival_time'][11:]}" for s in k["plan"]["stops"]) or "no stops"
        return ("finish", {"summary": f"Plan ready: {stops}; arrive {k['plan']['arrival_time'][11:]} with "
                                      f"{k['plan']['arrival_pct']}% charge. Each score lists its reasons."})


# ======================================================================== Replay
class ReplayModel:
    def __init__(self, log):
        self.q = deque(e for e in log if e["kind"] == "model")

    def generate(self, system, history, tools):
        if not self.q:
            raise RuntimeError("replay ran out of recorded model outputs")
        e = self.q.popleft()
        return {"text": e.get("text"), "calls": e.get("calls", [])}


class ReplayCore:
    def __init__(self, log):
        self.q = defaultdict(deque)
        for e in log:
            if e["kind"] == "core":
                self.q[e["name"]].append(e["result"])

    def next(self, name):
        if not self.q[name]:
            raise RuntimeError(f"replay ran out of recorded results for {name}")
        return self.q[name].popleft()


# ======================================================================== Gemini
DEFAULT_MODEL = os.environ.get("DYNAMIC_MODEL", "gemini-flash-latest")


class GeminiModel:
    def __init__(self, model=None, api_key=None, temperature=0.1):
        from google import genai
        from google.genai import types
        self.types = types
        self.client = genai.Client(api_key=api_key or os.environ.get("GEMINI_API_KEY"))
        self.model = model or DEFAULT_MODEL
        self.temperature = temperature

    def _contents(self, history):
        t = self.types
        out = []
        for h in history:
            if h["role"] == "user":
                out.append(t.Content(role="user", parts=[t.Part.from_text(text=h["text"])]))
            elif h["role"] == "model":
                parts = [t.Part.from_text(text=h["text"])] if h.get("text") else []
                for c in h.get("calls") or []:
                    p = t.Part(function_call=t.FunctionCall(name=c["name"], args=c.get("args") or {}))
                    if c.get("sig"):
                        p.thought_signature = base64.b64decode(c["sig"])   # Gemini 3 needs these echoed back
                    parts.append(p)
                out.append(t.Content(role="model", parts=parts or [t.Part.from_text(text="")]))
            else:
                out.append(t.Content(role="user", parts=[
                    t.Part.from_function_response(name=r["name"], response=r["response"]) for r in h["results"]]))
        return out

    def generate(self, system, history, tools):
        t = self.types
        cfg = t.GenerateContentConfig(
            system_instruction=system, temperature=self.temperature,
            tools=[t.Tool(function_declarations=[t.FunctionDeclaration(**d) for d in tools])],
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True))
        resp = self.client.models.generate_content(model=self.model, contents=self._contents(history), config=cfg)
        text, calls = [], []
        for p in (resp.candidates[0].content.parts or []) if resp.candidates else []:
            if p.function_call:
                c = {"name": p.function_call.name, "args": dict(p.function_call.args or {})}
                if getattr(p, "thought_signature", None):
                    c["sig"] = base64.b64encode(p.thought_signature).decode()
                calls.append(c)
            elif p.text and not getattr(p, "thought", False):
                text.append(p.text)
        return {"text": "\n".join(text) or None, "calls": calls}
