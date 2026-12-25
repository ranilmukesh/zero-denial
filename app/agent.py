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

# 2. Specialized Trace DB selected via TRACE_BACKEND=postgres|trajectdb|wisptracedb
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
        "You are the Healthcare EDI 837/835 Claims Diagnostic Agent. Intercept denied or malformed professional claims, inspect the CARC denial code, check payer repair precedents, and execute sandbox claim normalization.",
        "",
        "## Directives",
        "1. Only call `load_edi_scenario` if the user explicitly names one of the demo scenarios (`clean_claim`, `first_edi_denial`, `repeated_edi_denial`, `unsafe_upcoding_claim`). If raw claim fields are provided in the prompt, construct the JSON directly — do NOT call `load_edi_scenario`.",
        "2. Always call `run_edi_recovery_pipeline` with the claim JSON to normalize it safely in memory.",
        "3. Optionally call `query_knowledge_graph_precedents` once if helpful.",
        "",
        "## Strict Handoff",
        "- STOP immediately after `run_edi_recovery_pipeline` returns.",
        "- Do NOT evaluate payer compliance or submit the claim.",
        "- Return `claim_id`, `repaired_payload` (exact JSON object), `applied_rules` (exact JSON list), and `reused_learned_rules` verbatim.",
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
    tool_call_limit=3,
    instructions=[
        "## Role",
        "You are the Payer Compliance & HIPAA Audit Agent. You are the deterministic gatekeeper preventing duplicate submissions, upcoding, negative charges, or un-authorized high-dollar claims.",
        "",
        "## Directives",
        "1. Immediately run `evaluate_edi_compliance_gate` on the repaired claim.",
        "2. If `COMPLIANT`, run `submit_edi_claim_idempotent` (with `applied_rules`) using the deterministic `CLAIM:{payer_id}:{claim_id}` idempotency key.",
        "3. If `VIOLATIONS`, run `escalate_edi_claim` immediately for human certified coder review. NEVER bypass policy violations.",
        "4. Always run `export_compliance_audit` to write the W3C PROV-O HIPAA audit trail.",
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
        "Orchestrate autonomous, auditable Healthcare EDI 837/835 claim denial recovery between your diagnostic and compliance agents.",
        "",
        "## Strict Protocol",
        "1. Delegate the claim/scenario to `edi-diagnostic-agent` and WAIT for its result.",
        "2. Hand off `repaired_payload` and `applied_rules` to `payer-compliance-agent`.",
        "3. STOP delegating and produce the final recovery report.",
        "",
        "## Output Format",
        "### EDI 837/835 Claim Recovery Report",
        "**Claim Status:** [RESUBMITTED | ESCALATED]",
        "**Diagnostic Summary:** [1 sentence describing schema/CARC normalization and rule reuse]",
        "**Compliance & HIPAA Audit:** [Pass/Fail] | [Audit export path]",
    ],
)

# Backwards-compatible aliases
diagnostic_agent = edi_diagnostic_agent
compliance_agent = payer_compliance_agent
recovery_team = claims_recovery_team
agent = claims_recovery_team
