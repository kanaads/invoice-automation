"""Human-in-the-loop interrupt between approval and payment. No real LLM calls."""
import uuid

import pytest
from langgraph.types import Command

from src.invoice_agents.agents.approval import critic, generator
from src.invoice_agents.agents.ingestion import extractor
from src.invoice_agents.graph import build_graph
from src.invoice_agents.state import ApprovalDecision, CritiqueResult, Invoice, LineItem


def _invoice(total: float, currency: str = "USD") -> Invoice:
    return Invoice(
        invoice_id="INV-HR",
        vendor="Review Co",
        items=[LineItem(name="WidgetA", qty=2, unit_price=total / 2)],
        subtotal=total,
        total=total,
        currency=currency,
    )


@pytest.fixture
def stub_llm(monkeypatch):
    """Stubs extraction + reflection; returns a setter for the extracted invoice."""
    holder = {}
    monkeypatch.setattr(extractor, "extract_invoice", lambda raw_text, llm: holder["invoice"])
    monkeypatch.setattr(
        generator,
        "generate_decision",
        lambda invoice, previous_draft, critique, llm: ApprovalDecision(decision="APPROVE", reasoning="looks fine"),
    )
    monkeypatch.setattr(
        critic, "critique_decision", lambda invoice, draft_decision, llm: CritiqueResult(verdict="ACCEPT", feedback="")
    )
    return lambda invoice: holder.__setitem__("invoice", invoice)


def _start(graph):
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    state = graph.invoke(
        {
            "invoice_path": "data/invoices/invoice_1001.txt",
            "validation_flags": [],
            "reflection_count": 0,
            "steps_taken": [],
        },
        config,
    )
    return state, config


def test_high_value_approval_pauses_before_payment(fresh_db, stub_llm):
    stub_llm(_invoice(11000.0))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    state, _ = _start(graph)

    assert state["__interrupt__"]
    request = state["__interrupt__"][0].value
    assert request["invoice_id"] == "INV-HR"
    assert request["agent_decision"] == "APPROVE"
    assert state.get("payment_result") is None


def test_human_approve_resumes_to_payment(fresh_db, stub_llm):
    stub_llm(_invoice(11000.0))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    _, config = _start(graph)

    state = graph.invoke(Command(resume={"decision": "approve", "reviewer": "VP Finance", "note": "ok"}), config)

    assert state["approval_decision"] == "APPROVE"
    assert state["payment_result"]["status"] == "success"
    assert state["human_review"]["reviewer"] == "VP Finance"
    assert "human_review" in state["steps_taken"]


def test_human_reject_overrides_agent_approval(fresh_db, stub_llm):
    stub_llm(_invoice(11000.0))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    _, config = _start(graph)

    state = graph.invoke(Command(resume={"decision": "REJECT", "reviewer": "VP Finance", "note": "no PO"}), config)

    assert state["approval_decision"] == "REJECT"
    assert state.get("payment_result") is None
    assert "VP Finance" in state["rejection_log"]["reasoning"]


def test_warning_flag_pauses_low_value_approval(fresh_db, stub_llm):
    stub_llm(_invoice(500.0, currency="EUR"))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    state, _ = _start(graph)

    assert state["__interrupt__"]
    assert any("FOREIGN_CURRENCY" in r for r in state["__interrupt__"][0].value["reasons"])


def test_clean_low_value_skips_review(fresh_db, stub_llm):
    stub_llm(_invoice(500.0))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    state, _ = _start(graph)

    assert not state.get("__interrupt__")
    assert state["payment_result"]["status"] == "success"
    assert "human_review" not in state["steps_taken"]


def test_invalid_decision_is_refused(fresh_db, stub_llm):
    stub_llm(_invoice(11000.0))
    graph = build_graph(db_path=fresh_db, llm=object(), human_review=True)
    _, config = _start(graph)

    with pytest.raises(ValueError):
        graph.invoke(Command(resume={"decision": "maybe"}), config)
