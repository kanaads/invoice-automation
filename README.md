# Invoice Processing Automation

A multi-agent LangGraph pipeline that automates invoice processing end-to-end: **Ingestion → Validation → Approval → Human review → Payment**.

Designed for finance and accounts-payable workflows where routine invoice processing can be automated while preserving deterministic controls for validation and human oversight for higher-risk decisions.

## Setup

```bash
# 1. Activate your virtual environment (Mac/Linux: `source .venv/bin/activate`, Windows: `.\.venv\Scripts\activate`)
# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure an LLM backend in .env (LLM_BACKEND=groq|gemini|xai|openai|anthropic|ollama|bedrock)
# Copy .env.example to .env, then fill in the relevant API key(s)

# 4. Seed the inventory database
python main.py --setup

# 5. Run any invoice (pauses and prompts you if human review is required)
python main.py --invoice_path=data/invoices/invoice_1001.txt
python main.py --invoice_path=data/invoices/invoice_1001.txt --no_human_review   # fully automatic

# 6. Or use the web UI
streamlit run streamlit_app.py
```

### Web UI

`streamlit_app.py` opens at http://localhost:8501 with three tabs:

- **Process invoice:** pick a sample invoice or upload one, then watch each agent finish live. You see the extracted line items, validation flags, approval reasoning (with the reflection round count) and the full agent trace.
- **Review queue:** every run paused for human review, with Approve and Reject buttons, a reviewer name and an audit note.
- **Ledger & inventory:** the live SQLite tables (stock levels, paid invoices, rejections) plus a summary of this session's runs.

Use **Reset demo database** in the sidebar between demos, because payments deduct stock.

## Architecture

```mermaid
flowchart TD
    CLI([CLI: main.py]) --> Orchestrator
    UI([Streamlit: streamlit_app.py]) --> Orchestrator
    
    subgraph LangGraph Orchestrator
        direction TB
        Ingestion[Ingestion Agent<br><i>Format Router + LLM Extraction</i>]
        Validation[Validation Agent<br><i>Deterministic DB Checks</i>]
        Approval[Approval Agent<br><i>3-way Router + Reflection Loop</i>]
        Review{{Human Review<br><i>interrupt + resume</i>}}
        Payment[Payment Agent<br><i>Mock API + Stock Deduction</i>]
        
        Ingestion --> Validation
        Validation --> Approval
        Approval -->|"approved & (> $10K or warning flag)"| Review
        Approval -->|otherwise| Payment
        Review -->|human approve / reject| Payment
    end
    
    Orchestrator --> Ingestion
```

Each stage is its own compiled LangGraph sub-graph (`src/invoice_agents/agents/*/agent.py`), independently testable. The workflow uses SQLite for persistent state and a mock payment API as an external tool; it does not use RAG or long-term conversational memory. Full test suite: `python -m pytest tests/ -v` (100 tests).

## Scope & Assumptions

Deliberate cuts, so scope is explicit rather than something to infer from the code:

- **Human review state is in-memory.** Paused runs are checkpointed with LangGraph's
  `InMemorySaver`, so a pending review is lost if the CLI process or Streamlit server
  restarts. Swapping in `SqliteSaver` (already in `requirements.txt`) would make reviews
  survive restarts.
- **No reviewer authentication or roles.** The reviewer name is free text recorded in the
  audit trail; there's no login or approval-limit-per-role logic.
- **Single SQLite file, no concurrency handling.** `data/inventory.db` assumes one
  process at a time; there's no locking/retry strategy for concurrent writers.
- **Payment is a mock API.** `agents/payment/mock_api.py` simulates a successful
  payment call — no real payment gateway integration.
- **No invoice-revision/versioning support.** A resubmitted invoice with the same
  `invoice_id` is flagged `DUPLICATE_INVOICE` and rejected outright, even if it's a
  legitimate correction (adding a `revision` column is not supported in the current MVP).
- **LLM backend is swappable but only one is exercised by default.** `LLM_BACKEND`
  supports `groq|gemini|xai|openai|anthropic|ollama|bedrock` (`src/invoice_agents/llm.py`),
  but CI/local runs default to `groq`; the others aren't continuously verified.

---

## Demo: 4 corner-case scenarios

These are four edge cases that demonstrate specific design decisions, showing how the system handles complex, real-world data beyond just standard processing.

**Before each scenario below, reset the database** so scenarios don't interfere with each other (payment deducts real stock):

```bash
# Delete data/inventory.db then run:
python main.py --setup
```

### 1. Quantity aggregation across split line items

**Command:**
```bash
python main.py --invoice_path=data/invoices/invoice_1013.json
```

**What it demos:** INV-1013 orders `WidgetA` on *three separate lines* (15 + 5 + 2 units). Stock for WidgetA is 15. Each individual line is ≤15, so a naive "check each line against stock" validator would **pass this invoice**. My validator aggregates by item name *before* comparing to stock, catching the real total (22 > 15) — plus a second, independent issue: the stated total ($22,562.80) doesn't reconcile with subtotal+tax ($22,512.80), a $50 gap.

**Reasoning:** Real invoices split identical items across lines (bulk discount rows, rush-order add-ons, etc.). Validating line-by-line is the obvious-but-wrong implementation; aggregating first is what actually matches how inventory depletes in the real world.

**Code:** `src/invoice_agents/agents/validation/flags.py::aggregate_quantities()` groups by item name and sums *before* `compute_flags()` does any stock comparison. Same aggregated map is reused later by `payment/agent.py::_pay_node()` when deducting stock, so validation and deduction can never disagree about "how many of X was this invoice for."

**Expected result:** `REJECTED`, flags include `STOCK_MISMATCH` (×3 items) and `TOTAL_MISMATCH`.

---

### 2. The reflection loop (Generator → Critic) — the system's key differentiator

None of the 20 official invoices happen to be both clean *and* over $10K (the ones over $10K all have a stock issue), so I added one small synthetic fixture to actually exercise this path live.

**Command:**
```bash
python main.py --invoice_path=data/invoices/invoice_9001_demo_highvalue.txt
```

**What it demos:** A clean $11,500 invoice (over the $10K threshold, no validation flags) routes to a **Generator → Critic loop**: an LLM drafts an APPROVE/REJECT decision with reasoning, a second LLM call critiques that draft (ACCEPT or REVISE), and only an ACCEPT (or hitting the iteration cap) finalizes the decision. `reflection_count` in the output tells you how many rounds it took.

**Reasoning:** The architecture uses a "reflection or critique loop", not just a single LLM call. A single-pass LLM decision has no independent critique step; a second pass that's specifically prompted to be skeptical can catch weak reasoning before it becomes an audit trail. I capped it at 3 iterations (`MAX_REFLECTION_ITERATIONS` in `rules.py`) so a stubborn critic can't loop forever — verified by a test that force-monkeypatches the critic to always return REVISE and confirms the loop still terminates.

**Code:** `src/invoice_agents/agents/approval/agent.py` — `_generate_node` → `_critique_node` → conditional edge (`_critique_router`) either loops back to `generate` or moves to `finalize`. Branches A (blocking flags) and C (≤$10K clean) skip this entirely and make **zero LLM calls** — the reflection loop only runs where judgment genuinely matters.

**Expected result:** `PAID`, `steps_taken` includes `generate, critique, finalize`, `reflection_count >= 1`.

---

### 3. Fraud / social-engineering detection

**Command:**
```bash
python main.py --invoice_path=data/invoices/invoice_1003.txt
```

**What it demos:** INV-1003 is a fabricated invoice for 100 units of `FakeItem` ($100,000 total) from "Fraudster LLC," with urgency language ("Pay immediately to avoid penalties!!!"), a preference for wire transfer, and a due date of "yesterday." The extraction step doesn't just pull vendor/amount/items — it's explicitly prompted to notice social-engineering patterns and surface them as `fraud_signals`, which validation then turns into blocking `FRAUD_SIGNAL` flags. Separately, `FakeItem` is a real row in the inventory DB seeded at zero stock specifically as a fraud sentinel — so even without the language cues, ordering it trips `ZERO_STOCK_SUSPICIOUS`.

**Reasoning:** The system flags items not in inventory or out of stock, but treating suspicious *language* as a first-class signal goes beyond basic validation. In the real world with high error rates and frequent fraud, the content of the invoice, not just its numbers, is a powerful fraud signal.

**Code:** `extractor.py`'s system prompt instructs the LLM to populate `fraud_signals` on the `Invoice` model; `flags.py::compute_flags()` converts each into a blocking `FRAUD_SIGNAL` flag (last block in the function).

**Expected result:** `REJECTED`, flags include `ZERO_STOCK_SUSPICIOUS` and multiple `FRAUD_SIGNAL` entries.

---

### 4. Stateful duplicate-invoice detection (double-payment prevention)

**Command (run in this order, same database):**
```bash
python main.py --invoice_path=data/invoices/invoice_1004.json           # pays first
python main.py --invoice_path=data/invoices/invoice_1004_revised.json   # same invoice_id, rejected
```

**What it demos:** `invoice_1004_revised.json` carries the *same* `invoice_number` (`INV-1004`) as the original, just with an extra line item and a `"revision": "R1"` tag — a real-world pattern for a resubmitted/amended invoice. Because the first run already wrote a `paid_invoices` row for `INV-1004`, the second run's validation queries that table and finds it, flagging `DUPLICATE_INVOICE` and rejecting outright — regardless of the amount or how clean the revised line items are.

**Reasoning:** This is explicitly **stateful** — it can only be demonstrated with the two commands run in sequence against the same DB, not with either invoice in isolation (a detail worth calling out, since it's easy to write a test that accidentally checks each file independently and never actually exercises this path). Preventing double payment on a resubmitted invoice is one of the concrete business failure modes that cause massive manual-process costs.

**Code:** `agents/validation/db.py::check_duplicate()` — a parameterized `SELECT 1 FROM paid_invoices WHERE invoice_id = ?` — called from `flags.py::compute_flags()` before any other check. `agents/payment/agent.py::_pay_node()` writes the `paid_invoices` row via `record_payment()` only on a successful payment, which is what makes the second call's lookup succeed.

**Expected result:** first call → `PAID`; second call → `REJECTED` with `DUPLICATE_INVOICE`.

---

### 5. Human-in-the-loop review before payment

**Command:**
```bash
python main.py --invoice_path=data/invoices/invoice_9001_demo_highvalue.txt   # $11,500, clean
python main.py --invoice_path=data/invoices/invoice_1014.xml                  # EUR, warning flag
```
Or run either one from the Streamlit UI and decide in the **Review queue** tab.

**What it demos:** After the approval agent decides, the orchestrator checks whether a person must sign off. Any APPROVE over $10K, or any APPROVE carrying a non-blocking warning flag (such as `FOREIGN_CURRENCY`), stops at a LangGraph `interrupt()` *before* money moves. The reviewer sees the invoice, the agent's recommendation and reasoning, the number of reflection rounds, and the specific reasons review was triggered. They then approve or reject with a name and an audit note. The run resumes from its checkpoint with `Command(resume=...)`. Ingestion, validation and approval are not re-run, so no extra LLM calls are made.

**Reasoning:** The agent handles the volume and a person handles the risk. Rejections and clean low-value approvals don't need a human, so they skip review. A human REJECT overrides the agent's APPROVE and goes through the same rejection log as validation failures, with the reviewer named in the reasoning.

**Code:** `src/invoice_agents/agents/human_review.py` defines `needs_human_review()` (the trigger rule) and `human_review_node()` (the interrupt payload, decision validation and the audit record written to `state["human_review"]`). `graph.py::build_graph(human_review=True)` wires the conditional edge between approval and payment and compiles with a checkpointer. Tests in `tests/test_human_review.py` stub the LLM, so they run offline.

**Expected result:** the run pauses with `HUMAN REVIEW REQUIRED`. Approve → `PAID` with `human_review.reviewer` set. Reject → `REJECTED` with the reviewer's note in `rejection_log.reasoning`.

---

## Full regression check

```bash
python -m pytest tests/ -v
```

100 tests: unit (parsers, DB, flags, rules), integration (each sub-graph), human-review interrupt/resume, and end-to-end (all 20 official invoices + the stateful duplicate test). The end-to-end and reflection tests call the configured LLM and take a few minutes; the rest run offline in seconds.
