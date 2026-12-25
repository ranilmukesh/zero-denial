from agno.agent import Agent
from agno.db.postgres import PostgresDb
from agno.models.nvidia import Nvidia
from agno.team import Team, TeamMode
from agno.tracing import setup_tracing

from app.config import settings
from app.edi_claims import (
    escalate_edi_claim,
    evaluate_edi_compliance_gate,
    load_edi_scenario,
    run_edi_recovery_pipeline,
    submit_edi_claim_idempotent,
)
from app.semantica_integration import (
    export_compliance_audit,
    query_knowledge_graph_precedents,
    shared_context,
)
from app.trace_adapters import build_trace_db

# 1. Operational DB (sessions, memories, Agno 3.3.6 durable agno_jobs queue, app tables)
ops_url = settings.OPS_DB_URL or settings.NEON_DB_URL
if ops_url and ops_url.startswith(("postgresql", "postgres")):
    try:
        db = PostgresDb(db_url=ops_url, id="ops-postgres")
    except Exception as e:
        print(f"[Warning] Operational DB initialization failed: {e}")
        db = None
else:
    db = None

# 2. Specialized Trace DB selected via TRACE_BACKEND=postgres|trajectdb|wisptracedb|dual|dual_wisp
traces_db = build_trace_db(settings)
if traces_db is not None:
    try:
        setup_tracing(db=traces_db, batch_processing=False)
    except Exception as e:
        print(f"[Warning] Trace DB setup fallback ({settings.TRACE_BACKEND}): {e}")
        traces_db = None

# 3. LLM provider (fast 30B-100B NVIDIA NIM MoE model by default)
if settings.NVIDIA_API_KEY:
    model = Nvidia(
        id=settings.NVIDIA_MODEL,
        api_key=settings.NVIDIA_API_KEY,
        max_tokens=2048,
    )
else:
    model = Nvidia(
        id="nvidia/nemotron-3.5-lightning-30b-a3b",
        max_tokens=2048,
    )

# Bind Semantica shared context using serializable session state
shared_context.bind_agent("edi-claims-recovery")
context_session_state = {"semantica_context_id": "edi-claims-recovery"}


# ==========================================
# 1. EDI 837/835 Intake & Diagnostic Agent
# ==========================================
edi_diagnostic_agent = Agent(
    id="edi-diagnostic-agent",
    name="EDI 837/835 Claims Diagnostic Agent",
    model=model,
    db=db,
    session_state=context_session_state,
    tools=[
        load_edi_scenario,
        query_knowledge_graph_precedents,
        run_edi_recovery_pipeline,
    ],
    markdown=True,
    add_history_to_context=False,
    retries=0,
    tool_call_limit=3,
    instructions=[
        "## Role",
        "You are the Healthcare EDI 837/835 Claims Diagnostic Agent. Your sole job is to produce a normalized sandbox claim JSON object and rule list for downstream compliance review.",
        "",
        "## Input Routing (Follow Strictly)",
        "- **Case A — Raw claim fields are in the prompt** (e.g., `claim_id`, `payer_id`, `proc_code`, `total_charge`): Do **NOT** call `load_edi_scenario`. Build the JSON dict directly from the prompt values (preserve exact numbers/strings/codes — never invent or alter fields like `provider_npi` or `total_charge`).",
        "- **Case B — Only a demo scenario name is given** (`clean_claim`, `first_edi_denial`, `repeated_edi_denial`, `unsafe_upcoding_claim`): Call `load_edi_scenario` once.",
        "- **Case C — Duplicate-submission check with no full payload**: Still pass a minimal JSON dict containing `payer_id` and `claim_id` (plus any fields already provided in the handoff) — never return prose without JSON.",
        "",
        "## Mandatory Execution Step",
        "1. Always call `run_edi_recovery_pipeline(payload=<dict>)`. Never skip this tool and never fabricate a repaired payload in prose.",
        "2. Do NOT call `query_knowledge_graph_precedents` more than once (skip it if tool budget is tight).",
        "",
        "## Strict Handoff Contract (Verbatim JSON Only)",
        "- STOP immediately after `run_edi_recovery_pipeline` returns.",
        "- Output a single fenced `json` block containing the exact keys returned by the tool: `status`, `claim_id`, `payer_id`, `repaired_payload`, `applied_rules`, `reused_learned_rules`, and `validation_errors`.",
        "- Do NOT evaluate payer compliance, do NOT claim a claim was submitted/escalated, and do NOT paraphrase or drop fields from `repaired_payload`.",
    ],
)


# ==========================================
# 2. Payer Compliance & Clearinghouse Agent
# ==========================================
payer_compliance_agent = Agent(
    id="payer-compliance-agent",
    name="Payer Compliance & HIPAA Audit Agent",
    model=model,
    db=db,
    session_state=context_session_state,
    tools=[
        evaluate_edi_compliance_gate,
        submit_edi_claim_idempotent,
        escalate_edi_claim,
        export_compliance_audit,
    ],
    markdown=True,
    add_history_to_context=False,
    retries=0,
    tool_call_limit=4,
    instructions=[
        "## Role",
        "You are the Payer Compliance & HIPAA Audit Agent. You are the deterministic, zero-bypass gatekeeper protecting against duplicate billing, upcoding, invalid NPIs, negative/zero charges, and un-authorized high-dollar claims.",
        "",
        "## Mandatory Execution Order",
        "1. Extract the exact `repaired_payload` JSON object (and `applied_rules` list of dicts) provided by the Orchestrator. Always pass `repaired_payload` as a **JSON object/dict**, never as prose or a summary string.",
        "2. Call `evaluate_edi_compliance_gate(repaired_payload=<dict>)` first.",
        "   - If tool returns `INVALID_INPUT`: STOP and report `INVALID_INPUT` verbatim so the Orchestrator supplies the real JSON dict. Do NOT falsely call `escalate_edi_claim` claiming NPI/amount errors.",
        "   - If tool returns `COMPLIANT`: Call `submit_edi_claim_idempotent(repaired_payload=<dict>, applied_rules=<list_of_dicts>)`.",
        "   - If tool returns `VIOLATIONS`: Call `escalate_edi_claim(claim_payload=<dict>, reason=<exact violations>)`. NEVER bypass violations.",
        "3. Call `export_compliance_audit` to write the W3C PROV-O HIPAA audit trail (`.ttl`).",
        "",
        "## Grounding Rules (Anti-Hallucination)",
        "- Report `RESUBMITTED` **ONLY** if `submit_edi_claim_idempotent` returned `\"success\": true`. If any tool raises an error or returns `success: false`, report `FAILED` with the exact error string.",
        "- Report exact `idempotency_key`, `was_new` (`true` = newly submitted, `false` = duplicate prevented!), `escalation_id` (if escalated), and `file_path` returned by the tools.",
    ],
)


# ==========================================
# 3. Swarm Orchestrator (Agno 3.3.6 Team)
# ==========================================
claims_recovery_team = Team(
    id="edi-claims-recovery-team",
    name="Healthcare EDI 837/835 Denial Recovery Team",
    mode=TeamMode.coordinate,
    model=model,
    db=db,
    members=[edi_diagnostic_agent, payer_compliance_agent],
    session_state=context_session_state,
    add_history_to_context=False,
    retries=0,
    tool_call_limit=4,
    markdown=True,
    debug_mode=False,
    instructions=[
        "## Mission",
        "Orchestrate auditable Healthcare EDI 837/835 claim denial recovery between `edi-diagnostic-agent` and `payer-compliance-agent` with **zero hallucinated tool results**.",
        "",
        "## Strict Orchestration Protocol (2 Delegations Max)",
        "1. **Phase 1 — Diagnosis**: Delegate to `edi-diagnostic-agent`, passing the user's **complete raw claim fields verbatim**. Wait for the fenced JSON result containing `repaired_payload` and `applied_rules`.",
        "2. **Phase 2 — Compliance & Action**: Delegate to `payer-compliance-agent`, **embedding the exact `repaired_payload` JSON object and `applied_rules` JSON list verbatim** (never summarize them into prose!).",
        "3. **Phase 3 — Final Report**: STOP delegating and synthesize strictly from the tool outputs received.",
        "",
        "## Anti-Hallucination Rules",
        "- NEVER write `RESUBMITTED` unless `submit_edi_claim_idempotent` actually returned `\"success\": true`.",
        "- If `was_new` is `false`, clearly state **DUPLICATE PREVENTED (no second claim sent)**.",
        "- Every ID, violation, escalation ID, idempotency key, and audit file path in your report MUST come verbatim from a tool response.",
        "",
        "## Output Format",
        "### EDI 837/835 Claim Recovery Report",
        "**Claim ID / Payer:** [claim_id] / [payer_id]",
        "**Final Status:** [RESUBMITTED | DUPLICATE_PREVENTED | ESCALATED | FAILED]",
        "**Diagnostic Summary:** [1 sentence describing exact schema/CARC normalization + `reused_learned_rules`]",
        "**Compliance & Evidence:** [Pass/Fail] | Idempotency Key: `[key]` | `was_new`: `[true/false/n/a]` | Escalation ID: `[id/none]`",
        "**HIPAA Audit Export:** `[exact file_path]`",
    ],
)

# Backwards-compatible aliases
diagnostic_agent = edi_diagnostic_agent
compliance_agent = payer_compliance_agent
recovery_team = claims_recovery_team
agent = claims_recovery_team
