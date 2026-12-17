"""CLI entry point: python main.py --invoice_path=... or python main.py --setup"""
import argparse
import json
import uuid

from langgraph.types import Command

from setup_db import setup_db
from src.invoice_agents.graph import build_graph


def _initial_state(invoice_path: str) -> dict:
    return {
        "invoice_path": invoice_path,
        "validation_flags": [],
        "reflection_count": 0,
        "steps_taken": [],
    }


def _prompt_reviewer(request: dict) -> dict:
    print("\n=== HUMAN REVIEW REQUIRED ===")
    print(f"Invoice:  {request['invoice_id']}  {request['vendor']}  {request['total']} {request['currency']}")
    print(f"Agent:    {request['agent_decision']} ({request['reflection_count']} reflection round(s))")
    print(f"Reason:   {request['agent_reasoning']}")
    for reason in request["reasons"]:
        print(f"  - {reason}")
    decision = ""
    while decision not in ("APPROVE", "REJECT"):
        decision = input("Decision [approve/reject]: ").strip().upper()
    reviewer = input("Reviewer name: ").strip()
    note = input("Note (optional): ").strip()
    return {"decision": decision, "reviewer": reviewer, "note": note}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--invoice_path")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument(
        "--no_human_review", action="store_true", help="Skip the pause for high-value/flagged approvals"
    )
    args = parser.parse_args()

    if args.setup:
        setup_db()
        print("Inventory database ready at data/inventory.db")
        return

    if not args.invoice_path:
        parser.error("--invoice_path is required unless --setup is passed")

    graph = build_graph(human_review=not args.no_human_review)
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    state = graph.invoke(_initial_state(args.invoice_path), config)
    while state.get("__interrupt__"):
        review = _prompt_reviewer(state["__interrupt__"][0].value)
        state = graph.invoke(Command(resume=review), config)

    status = "PAID" if state.get("approval_decision") == "APPROVE" else "REJECTED"
    result = {
        "invoice_path": args.invoice_path,
        "status": status,
        "extracted_invoice": state.get("extracted_invoice"),
        "validation_flags": state.get("validation_flags"),
        "approval_decision": state.get("approval_decision"),
        "approval_reasoning": state.get("approval_reasoning"),
        "reflection_count": state.get("reflection_count"),
        "human_review": state.get("human_review"),
        "payment_result": state.get("payment_result"),
        "rejection_log": state.get("rejection_log"),
        "steps_taken": state.get("steps_taken"),
    }

    invoice = state.get("extracted_invoice") or {}
    vendor = invoice.get("vendor", "?")
    invoice_id = invoice.get("invoice_id", "?")
    if status == "PAID":
        print(f"✅ PAID — {invoice_id}  {vendor}  ${invoice.get('total', '?')}")
    else:
        flag_types = [f["type"] for f in state.get("validation_flags") or []]
        reason = ", ".join(flag_types) if flag_types else state.get("approval_reasoning", "?")
        print(f"❌ REJECTED — {invoice_id}  {vendor}  reason: {reason}")
    print()
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
