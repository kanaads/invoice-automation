"""Human-in-the-loop checkpoint between approval and payment.

Pauses the graph with a LangGraph interrupt() whenever an APPROVE decision is
high-value or carries warning flags. The run resumes with
Command(resume={"decision": "APPROVE"|"REJECT", "reviewer": str, "note": str}).
"""
from datetime import datetime, timezone

from langgraph.types import interrupt

from src.invoice_agents.agents.approval.rules import APPROVAL_THRESHOLD
from src.invoice_agents.state import InvoiceState
from src.invoice_agents.utils.logging import get_logger

VALID_DECISIONS = ("APPROVE", "REJECT")

logger = get_logger()


def needs_human_review(state: InvoiceState) -> bool:
    """Only approvals are gated: rejections are already the safe outcome."""
    if state.get("approval_decision") != "APPROVE":
        return False
    invoice = state.get("extracted_invoice") or {}
    return invoice.get("total", 0) > APPROVAL_THRESHOLD or bool(state.get("validation_flags"))


def _review_reasons(state: InvoiceState) -> list[str]:
    invoice = state.get("extracted_invoice") or {}
    reasons = []
    if invoice.get("total", 0) > APPROVAL_THRESHOLD:
        reasons.append(f"Amount {invoice['total']:,.2f} exceeds the {APPROVAL_THRESHOLD:,} threshold")
    reasons.extend(f"Warning flag {f['type']}: {f['message']}" for f in state.get("validation_flags") or [])
    return reasons


def human_review_node(state: InvoiceState) -> dict:
    invoice = state.get("extracted_invoice") or {}
    review = interrupt(
        {
            "invoice_id": invoice.get("invoice_id"),
            "vendor": invoice.get("vendor"),
            "total": invoice.get("total"),
            "currency": invoice.get("currency"),
            "agent_decision": state.get("approval_decision"),
            "agent_reasoning": state.get("approval_reasoning"),
            "reflection_count": state.get("reflection_count", 0),
            "reasons": _review_reasons(state),
        }
    )

    decision = str(review.get("decision", "")).upper()
    if decision not in VALID_DECISIONS:
        raise ValueError(f"Human review decision must be one of {VALID_DECISIONS}, got {decision!r}")
    reviewer = review.get("reviewer") or "unknown reviewer"
    note = review.get("note") or ""

    record = {
        "decision": decision,
        "reviewer": reviewer,
        "note": note,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }
    logger.info("human_review: %s by %s (%s)", decision, reviewer, invoice.get("invoice_id"))
    return {
        "approval_decision": decision,
        "approval_reasoning": (
            f"{state.get('approval_reasoning')} | Human review by {reviewer}: {decision}"
            + (f" -- {note}" if note else "")
        ),
        "human_review": record,
        "steps_taken": ["human_review"],
    }
