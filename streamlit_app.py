"""Streamlit demo UI: streamlit run streamlit_app.py"""
import os
import sqlite3
import uuid
from pathlib import Path

import pandas as pd
import streamlit as st
from langgraph.types import Command

from setup_db import DB_PATH, setup_db
from src.invoice_agents.graph import build_graph

INVOICE_DIR = Path("data/invoices")
UPLOAD_DIR = Path("data/uploads")

STAGES = [
    ("ingestion", "Ingestion", "Parse file + LLM structured extraction"),
    ("validation", "Validation", "Deterministic checks against SQLite inventory"),
    ("approval", "Approval", "Rules or Generator → Critic reflection loop"),
    ("human_review", "Human review", "Pause for a person on risky approvals"),
    ("payment", "Payment", "Mock payment + stock deduction, or rejection log"),
]

st.set_page_config(page_title="Invoice Approval Agent", page_icon="🧾", layout="wide")


@st.cache_resource
def get_graph():
    if not Path(DB_PATH).exists():
        setup_db()
    return build_graph(human_review=True)


def md(text) -> str:
    """Streamlit markdown treats $...$ as LaTeX; LLM reasoning is full of dollar amounts."""
    return str(text).replace("$", "\\$")


def _session():
    st.session_state.setdefault("runs", {})
    st.session_state.setdefault("active", None)
    return st.session_state["runs"]


def _refresh(run: dict) -> None:
    snapshot = get_graph().get_state(run["config"])
    run["state"] = snapshot.values
    run["pending"] = snapshot.interrupts[0].value if snapshot.interrupts else None


def _run_stream(run: dict, graph_input) -> None:
    labels = {key: label for key, label, _ in STAGES}
    with st.status("Running agents…", expanded=True) as status:
        for chunk in get_graph().stream(graph_input, run["config"], stream_mode="updates"):
            for node in chunk:
                if node == "__interrupt__":
                    st.write("⏸️ **Human review** — paused, waiting for a reviewer")
                else:
                    st.write(f"✅ **{labels.get(node, node)}** done")
        _refresh(run)
        if run["pending"]:
            status.update(label="Paused for human review", state="running", expanded=False)
        else:
            status.update(label="Pipeline complete", state="complete", expanded=False)


def start_run(invoice_path: str) -> None:
    thread_id = str(uuid.uuid4())
    run = {
        "id": thread_id,
        "path": invoice_path,
        "config": {"configurable": {"thread_id": thread_id}},
        "state": {},
        "pending": None,
    }
    _session()[thread_id] = run
    st.session_state["active"] = thread_id
    _run_stream(
        run,
        {"invoice_path": invoice_path, "validation_flags": [], "reflection_count": 0, "steps_taken": []},
    )


def resume_run(run: dict, decision: str, reviewer: str, note: str) -> None:
    _run_stream(run, Command(resume={"decision": decision, "reviewer": reviewer, "note": note}))


def outcome(run: dict) -> str:
    if run["pending"]:
        return "AWAITING REVIEW"
    if run["state"].get("payment_result"):
        return "PAID"
    return "REJECTED"


def render_stage_track(run: dict) -> None:
    steps = run["state"].get("steps_taken") or []
    done = {
        "ingestion": "extract" in steps or "extract_failed" in steps,
        "validation": any(s.startswith("validate") for s in steps),
        "approval": any(s in steps for s in ("reject_blocking", "approve_rule", "finalize")),
        "human_review": "human_review" in steps,
        "payment": "pay" in steps or "reject" in steps,
    }
    cols = st.columns(len(STAGES))
    for col, (key, label, desc) in zip(cols, STAGES):
        if key == "human_review" and run["pending"]:
            icon = "⏸️"
        elif done[key]:
            icon = "✅"
        elif key == "human_review" and done["payment"]:
            icon = "➖"
        else:
            icon = "⚪"
        col.markdown(f"**{icon} {label}**  \n<small>{desc}</small>", unsafe_allow_html=True)


def render_review_form(run: dict, location: str) -> None:
    req = run["pending"]
    with st.container(border=True):
        st.subheader(f"⏸️ Human review required — {req['invoice_id']}")
        st.markdown(
            f"**{md(req['vendor'] or '—')}** · {req['total']:,.2f} {req['currency']} · "
            f"agent recommends **{req['agent_decision']}** after {req['reflection_count']} reflection round(s)"
        )
        st.markdown("**Why this needs a human:**")
        for reason in req["reasons"]:
            st.markdown(f"- {md(reason)}")
        st.markdown(f"**Agent reasoning:** {md(req['agent_reasoning'])}")

        with st.form(key=f"review-{location}-{run['id']}"):
            reviewer = st.text_input("Reviewer", value="VP Finance")
            note = st.text_area("Note for the audit log", placeholder="e.g. Confirmed against PO-4471")
            a, r = st.columns(2)
            approve = a.form_submit_button("✅ Approve & pay", type="primary", width="stretch")
            reject = r.form_submit_button("❌ Reject", width="stretch")
        if approve or reject:
            resume_run(run, "APPROVE" if approve else "REJECT", reviewer, note)
            st.rerun()


def render_run(run: dict) -> None:
    state = run["state"]
    invoice = state.get("extracted_invoice") or {}
    result = outcome(run)

    render_stage_track(run)
    st.divider()

    total = invoice.get("total")
    c1, c2, c3 = st.columns([1, 1, 1.3])
    c1.metric("Invoice", invoice.get("invoice_id", "—"))
    c2.metric(f"Total ({invoice.get('currency', '')})", f"{total:,.0f}" if total is not None else "—")
    c3.metric("Outcome", result)
    st.caption(f"Vendor: {md(invoice.get('vendor') or '—')}")

    if run["pending"]:
        render_review_form(run, "process")
    elif result == "PAID":
        st.success(f"Paid — transaction `{state['payment_result'].get('transaction_id')}`")
    else:
        st.error("Rejected")

    left, right = st.columns(2)
    with left:
        st.markdown("#### Validation flags")
        flags = state.get("validation_flags") or []
        if not flags:
            st.info("No flags — invoice is clean.")
        for f in flags:
            (st.error if f.get("blocking", True) else st.warning)(f"**{f['type']}** — {md(f['message'])}")

        st.markdown("#### Extracted line items")
        if invoice.get("items"):
            st.dataframe(pd.DataFrame(invoice["items"]), hide_index=True, width="stretch")
        elif state.get("ingestion_error"):
            st.error(f"Extraction failed: {state['ingestion_error']}")

    with right:
        st.markdown("#### Approval")
        st.markdown(md(state.get("approval_reasoning") or "—"))
        if state.get("reflection_count"):
            st.caption(f"Generator → Critic reflection rounds: {state['reflection_count']}")
        if state.get("human_review"):
            hr = state["human_review"]
            reviewed_at = hr["reviewed_at"][:19].replace("T", " ")
            st.markdown(f"**Human decision:** {hr['decision']} by {md(hr['reviewer'])} at {reviewed_at} UTC")
            if hr["note"]:
                st.caption(md(hr["note"]))

        st.markdown("#### Agent trace")
        st.code(" → ".join(state.get("steps_taken") or []), language=None)

    with st.expander("Raw state (JSON)"):
        st.json({k: v for k, v in state.items() if k != "raw_text"})
    if state.get("raw_text"):
        with st.expander("Source document text"):
            st.text(state["raw_text"])


def read_table(name: str) -> pd.DataFrame:
    conn = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql_query(f"SELECT * FROM {name}", conn)  # table names are hard-coded below
    finally:
        conn.close()


# ---------- Layout ----------

runs = _session()
try:
    get_graph()
except Exception as exc:  # noqa: BLE001 -- surface misconfiguration instead of a raw traceback
    st.error(
        "The LLM backend could not be initialised. Set `LLM_BACKEND` and the matching API key "
        f"(e.g. `XAI_API_KEY`) in `.env` or the app's secrets.\n\n`{type(exc).__name__}`"
    )
    st.stop()

with st.sidebar:
    st.title("🧾 Invoice Agent")
    st.caption(f"LLM backend: `{os.environ.get('LLM_BACKEND', 'groq')}`")
    st.markdown(
        "**Human review triggers on** approvals over \\$10,000 or approvals carrying a warning flag "
        "(e.g. foreign currency)."
    )
    if st.button("Reset demo database", width="stretch"):
        Path(DB_PATH).unlink(missing_ok=True)
        setup_db()
        st.toast("Inventory, payments and rejections reset")

pending_count = sum(1 for r in runs.values() if r["pending"])
with st.sidebar:
    st.metric("Awaiting human review", pending_count)

# Tab labels must stay constant: Streamlit resets the selected tab when a label changes.
tab_process, tab_queue, tab_ledger = st.tabs(["Process invoice", "Review queue", "Ledger & inventory"])

with tab_process:
    files = sorted(p.name for p in INVOICE_DIR.iterdir() if p.is_file())
    default = files.index("invoice_9001_demo_highvalue.txt") if "invoice_9001_demo_highvalue.txt" in files else 0
    c1, c2 = st.columns([2, 1])
    choice = c1.selectbox("Sample invoice", files, index=default)
    upload = c2.file_uploader("…or upload one", type=["txt", "json", "csv", "xml", "pdf"])

    if st.button("▶ Run pipeline", type="primary"):
        if upload is not None:
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            path = UPLOAD_DIR / Path(upload.name).name
            path.write_bytes(upload.getvalue())
        else:
            path = INVOICE_DIR / choice
        start_run(path.as_posix())
        st.rerun()

    active = runs.get(st.session_state["active"])
    if active:
        st.markdown(f"##### `{active['path']}`")
        render_run(active)

with tab_queue:
    pending = [r for r in runs.values() if r["pending"]]
    if not pending:
        st.info("Nothing waiting for review.")
    for run in pending:
        render_review_form(run, "queue")

with tab_ledger:
    st.markdown("#### This session")
    if runs:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "file": r["path"],
                        "invoice": (r["state"].get("extracted_invoice") or {}).get("invoice_id"),
                        "outcome": outcome(r),
                        "flags": ", ".join(f["type"] for f in r["state"].get("validation_flags") or []),
                        "reviewer": (r["state"].get("human_review") or {}).get("reviewer"),
                    }
                    for r in runs.values()
                ]
            ),
            hide_index=True,
            width="stretch",
        )
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("#### Inventory")
        st.dataframe(read_table("inventory"), hide_index=True, width="stretch")
        st.markdown("#### Paid invoices")
        st.dataframe(read_table("paid_invoices"), hide_index=True, width="stretch")
    with c2:
        st.markdown("#### Rejections")
        st.dataframe(read_table("rejections"), hide_index=True, width="stretch")
