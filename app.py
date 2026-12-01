"""DynAmic - agentic EV trip planner (Streamlit UI).

Run:  streamlit run app.py
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd
import streamlit as st

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from dynamic import sim
from dynamic.agent import quota
from dynamic.agent.filter import clean
from dynamic.api import RUNS_DIR, Session, replay

st.set_page_config(page_title="DynAmic EV trip planner", page_icon="⚡", layout="wide")

CARS = ["Tata Nexon EV", "Mahindra BE 6", "Other (type below)"]
STATUS_LABEL = {
    "ready": ("Plan ready", "success"), "driving": ("Driving", "info"), "arrived": ("Arrived", "success"),
    "awaiting_approval": ("Waiting for your approval", "warning"), "question": ("Agent has a question", "warning"),
    "handed_back": ("Handed back to you", "error"), "stranded": ("Stranded", "error"),
    "planning": ("Planning", "info"),
}


# ------------------------------------------------------------------ state
def sess() -> Session | None:
    return st.session_state.get("sess")


def new_session() -> Session:
    backend = st.session_state.get("backend", "scripted")
    s = Session(llm_mode=backend)
    st.session_state["sess"] = s
    return s


def show_error(e: Exception):
    st.error(clean(f"{type(e).__name__}: {e}"))


# ------------------------------------------------------------------ widgets
def status_banner(v: dict):
    label, kind = STATUS_LABEL.get(v["status"], (v["status"], "info"))
    getattr(st, kind)(f"**{label}**" + (f" — {v['summary']}" if v.get("summary") else ""))


def score_badge(title: str, score: dict | None):
    if not score:
        st.caption(f"{title}: not checked yet")
        return
    val = score["value"]
    colour = "green" if val >= 70 else "orange" if val >= 50 else "red"
    st.markdown(f"**{title}:** :{colour}[{val}/100]")
    st.caption("Because: " + "; ".join(score["reasons"]))
    if score["unknowns"]:
        st.caption("Unknown: " + ", ".join(score["unknowns"]))


def stops_view(stops: list, completed: list | None = None):
    done = {c["charger_id"] for c in (completed or [])}
    if not stops:
        st.info("No charging stops needed for this leg.")
    for i, s in enumerate(stops):
        tag = " ✓ done" if s["charger_id"] in done else ""
        with st.container(border=True):
            c1, c2, c3 = st.columns([2, 1.3, 1.3])
            with c1:
                st.markdown(f"**Stop {i + 1}: {s['name']}**{tag}  \n{s.get('town', '')} · km {s['km']} · {s['power_kw']} kW"
                            + (f" · status: `{s.get('status') or 'unknown'}`" if "status" in s else ""))
                st.write(f"Arrive **{s['arrival_time'][-5:]}** at **{s['arrival_pct']:.0f}%** → charge to "
                         f"**{s['target_pct']}%** in **{s['charge_min']} min**"
                         + (f" (+{s['wait_min']} min wait)" if s.get("wait_min") else ""))
                pb = s.get("plan_b")
                st.caption(f"Plan B: {pb['name']} (km {pb['km']}, arrive at {pb['arrival_pct']:.0f}%)" if pb
                           else "Plan B: none prepared")
                if s.get("predicted") and s["predicted"].get("arrival_time"):
                    p = s["predicted"]
                    st.caption(f"Now predicted: arrive {p['arrival_time'][-5:]} at {p['arrival_pct']:.0f}%")
            with c2:
                score_badge("Reliability", s.get("reliability"))
            with c3:
                score_badge("Night confidence", s.get("night_confidence"))


def legs_view(legs: list):
    if not legs:
        return
    df = pd.DataFrame(legs)[["from", "to", "distance_km", "drive_min", "traffic_level", "traffic_known",
                             "reserve_pct", "departure_pct", "arrival_pct"]]
    df.columns = ["From", "To", "km", "Drive min", "Traffic", "Traffic known", "Reserve %", "Leave %", "Arrive %"]
    st.dataframe(df, hide_index=True, width="stretch")


def approval_card(v: dict, key: str):
    a = v.get("pending_approval")
    if not a:
        return
    with st.container(border=True):
        kind = "Switch to Plan B" if a["type"] == "switch_charger" else "Re-plan the rest of the trip"
        st.markdown(f"### ⏸ {kind}")
        st.write(f"**Why:** {a['reason']}")
        if a["type"] == "switch_charger":
            st.write(f"**{a['from']} → {a['to']}**")
        p = a["proposal"]
        st.caption(f"Proposed arrival {str(p.get('arrival_time'))[-5:]} at {p.get('arrival_pct')}%")
        if p.get("problems"):
            st.warning("Open issues in this proposal: " + "; ".join(str(x) for x in p["problems"]))
        st.dataframe(pd.DataFrame(p["stops"])[["name", "km", "arrival_time", "arrival_pct", "target_pct", "charge_min",
                                               "plan_b"]] if p["stops"] else pd.DataFrame(),
                     hide_index=True, width="stretch")
        c1, c2, _ = st.columns([1, 1, 4])
        if c1.button("Approve", type="primary", key=f"approve_{key}"):
            try:
                sess().respond(a["id"], "approve")
            except Exception as e:  # noqa: BLE001
                show_error(e)
            st.rerun()
        if c2.button("Reject", key=f"reject_{key}"):
            try:
                sess().respond(a["id"], "reject")
            except Exception as e:  # noqa: BLE001
                show_error(e)
            st.rerun()


def question_card(v: dict, key: str):
    if v["status"] != "question" or not v.get("question"):
        return
    with st.container(border=True):
        st.markdown(f"### ❓ {v['question']}")
        with st.form(f"answer_{key}"):
            ans = st.text_input("Your answer")
            car_fix = st.selectbox("Correct the car (optional)", ["(no change)"] + CARS[:2])
            pct_fix = st.number_input("Battery % (optional, 0 = no change)", 0, 100, 0)
            if st.form_submit_button("Send"):
                updates = {}
                if car_fix != "(no change)":
                    updates["car"] = car_fix
                if pct_fix:
                    updates["battery_pct"] = pct_fix
                try:
                    sess().answer(ans or "see updates", updates or None)
                except Exception as e:  # noqa: BLE001
                    show_error(e)
                st.rerun()


def replan_log_view(v: dict):
    if v.get("replan_log"):
        st.markdown(f"**Re-plan log** ({v['replans_left']} of 5 left)")
        st.dataframe(pd.DataFrame(v["replan_log"]), hide_index=True, width="stretch")
    for f in v.get("flags", []):
        st.warning(f"Flagged: {f['name']} — {f['reason']}")


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.title("⚡ DynAmic")
    st.caption("Agentic EV trip planner · Bengaluru → Mangaluru")
    has_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    options = ["scripted"] + (["gemini"] if has_key else [])
    st.session_state["backend"] = st.radio(
        "Agent model", options, format_func=lambda x: {"scripted": "Offline (scripted, no API)",
                                                       "gemini": "Gemini Flash (live)"}[x],
        help="Live runs count against the daily budget. Set GEMINI_API_KEY in .env to enable.")
    if has_key:
        st.caption(f"Live runs left today: {quota.remaining()} of {quota.daily_limit()}")
    else:
        st.caption("No GEMINI_API_KEY found; running offline.")
    if sess() and sess().state:
        st.divider()
        st.caption(f"Run `{sess().state['run_id']}` · {sess().state['llm']}")
        if st.button("New trip"):
            st.session_state.pop("sess", None)
            st.rerun()

tab_plan, tab_drive, tab_log = st.tabs(["🗺️ Plan", "🚗 Drive simulator", "📜 Run log & replay"])

# ------------------------------------------------------------------ plan tab
with tab_plan:
    with st.form("trip"):
        c1, c2, c3, c4 = st.columns(4)
        car = c1.selectbox("Car", CARS)
        car_other = c1.text_input("Other car", placeholder="e.g. MG ZS EV")
        pct = c2.slider("Battery now (%)", 5, 100, 90)
        d = c3.date_input("Departure date", date(2026, 12, 5))
        t = c3.time_input("Departure time", time(6, 0))
        mode = c4.radio("Mode", ["fastest", "comfort"], horizontal=True)
        go = st.form_submit_button("Plan trip", type="primary")
    if go:
        chosen = car_other.strip() if car == CARS[2] else car
        try:
            new_session().plan_trip({"car": chosen, "battery_pct": pct,
                                     "depart_time": datetime.combine(d, t).strftime("%Y-%m-%dT%H:%M"), "mode": mode})
        except Exception as e:  # noqa: BLE001
            show_error(e)

    s = sess()
    if s and s.state:
        v = s.view()
        status_banner(v)
        question_card(v, "plan")
        approval_card(v, "plan")
        if v.get("plan"):
            p = v["plan"]
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Route", v["route"]["name"] or v["route"]["id"])
            m2.metric("Arrival", (p.get("arrival_time") or "")[-5:])
            m3.metric("Arrive with", f"{p.get('arrival_pct', 0):.0f}%")
            m4.metric("Driving + charging", f"{p.get('total_drive_min', 0)} + {p.get('total_charge_min', 0)} min")
            st.subheader("Charging stops")
            stops_view(p["stops"], (v.get("drive") or {}).get("completed_stops"))
            st.subheader("Legs")
            legs_view(p["legs"])
            replan_log_view(v)

# ------------------------------------------------------------------ drive tab
with tab_drive:
    scenarios = sim.list_scenarios()
    pick = st.selectbox("Scenario", scenarios, format_func=lambda x: x["name"])
    st.caption(pick["description"])
    c1, c2, c3, c4 = st.columns(4)
    if c1.button("Start drive (new run)", type="primary"):
        try:
            new_session().start_drive(pick["id"])
        except Exception as e:  # noqa: BLE001
            show_error(e)
    s = sess()
    driving = bool(s and s.state and s.state.get("drive"))
    if c2.button("Step", disabled=not driving):
        try:
            s.step_drive()
        except Exception as e:  # noqa: BLE001
            show_error(e)
    if c3.button("Run until something happens", disabled=not driving):
        try:
            for _ in range(60):
                v = s.step_drive()
                if v["status"] != "driving" or (v["drive"] and any(
                        e["type"] not in ("waiting",) for e in v["drive"]["new_events"])):
                    break
        except Exception as e:  # noqa: BLE001
            show_error(e)
    auto = c4.toggle("Auto-approve", help="Approve every proposal automatically (for recovery runs)")
    if auto and driving and s.state["status"] == "awaiting_approval":
        s.respond(s.state["pending_approval"]["id"], "approve")

    if s and s.state:
        v = s.view()
        status_banner(v)
        if not v.get("drive"):
            question_card(v, "drive")
            approval_card(v, "drive")
            st.info("Resolve the planning step above, then press Start drive again." if v["status"] != "ready"
                    else "Plan ready. Press Start drive.")
        else:
            dv = v["drive"]
            dest = v["plan"]["legs"][-1]["to_km"] if v.get("plan") and v["plan"]["legs"] else 352
            st.progress(min(1.0, dv["position_km"] / dest), text=f"km {dv['position_km']:.0f} of {dest}")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Battery", f"{dv['battery_pct']:.0f}%")
            m2.metric("Clock", dv["clock"][-5:])
            m3.metric("Step", dv["step"])
            m4.metric("Consumption", f"x{dv['consumption_factor']}")
            for e in dv["new_events"]:
                st.toast(e["detail"])
                st.markdown(f"• **{e['type']}** — {e['detail']}")
            question_card(v, "drive")
            approval_card(v, "drive")
            left, right = st.columns([3, 2])
            with left:
                st.subheader("Remaining plan")
                if v.get("plan"):
                    stops_view(v["plan"]["stops"], dv["completed_stops"])
                replan_log_view(v)
            with right:
                st.subheader("Battery along the drive")
                if dv["trace"]:
                    st.line_chart(pd.DataFrame(dv["trace"]).set_index("km")["battery_pct"])
                if dv["completed_stops"]:
                    st.markdown("**Charged at**")
                    st.dataframe(pd.DataFrame(dv["completed_stops"]), hide_index=True)

# ------------------------------------------------------------------ log tab
with tab_log:
    s = sess()
    if s and s.state:
        log = s.run_log()
        st.caption(f"{len(log)} entries · every model response, tool call, result and decision")
        rows = []
        for e in log:
            if e["kind"] == "llm":
                c = e["calls"][0] if e["calls"] else {}
                rows.append({"#": e["seq"], "kind": "model", "what": f"→ {c.get('name')}({json.dumps(c.get('args'))})"})
            elif e["kind"] == "tool":
                r = e["result"]
                rows.append({"#": e["seq"], "kind": "tool", "what": f"{e['name']}: ok={r.get('ok')} "
                             + (str(r.get("error")) if r.get("error") else "")})
            else:
                rest = {k: v for k, v in e.items() if k not in ("seq", "kind", "wall_time", "raw")}
                rows.append({"#": e["seq"], "kind": e["kind"], "what": json.dumps(rest, default=str)[:200]})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", height=420)
        st.download_button("Download run log (JSON)", json.dumps({"run_id": s.state["run_id"], "actions": s.state["actions"],
                                                                  "log": log}, indent=1, default=str),
                           file_name=f"{s.state['run_id']}.json")
    st.divider()
    st.subheader("Replay a saved run (no API calls)")
    files = sorted(Path(RUNS_DIR).glob("2*.json"), reverse=True) if Path(RUNS_DIR).exists() else []
    if files:
        f = st.selectbox("Saved runs", files, format_func=lambda p: p.stem)
        if st.button("Replay"):
            try:
                r = replay(f)
                st.session_state["sess"] = r["session"]
                (st.success if r["matched"] else st.warning)(
                    "Replay matched the recording step for step." if r["matched"]
                    else "Replay diverged from the recording.")
            except Exception as e:  # noqa: BLE001
                show_error(e)
    else:
        st.caption("No saved runs yet. Every run is saved to runs/ automatically.")
