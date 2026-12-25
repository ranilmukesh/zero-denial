import json
from types import SimpleNamespace

from app.edi_claims import (
    DEFAULT_PAYER_ALIASES,
    EDI_DEMO_SCENARIOS,
    evaluate_payer_policy_guardrails,
    load_edi_scenario,
    make_claim_idempotency_key,
    mask_phi_patient_id,
    repair_edi_claim_in_sandbox,
    validate_edi_837_claim,
)
from app.trace_adapters import DualWriteTraceDb, TrajectTraceDb, WispTraceDb, build_trace_db


def test_clean_edi_837_claim_passes_validation_and_policy():
    payload = EDI_DEMO_SCENARIOS["clean_claim"]["payload"]
    assert validate_edi_837_claim(payload).valid is True
    assert evaluate_payer_policy_guardrails(payload).compliant is True


def test_first_edi_denial_repairs_in_sandbox_and_attaches_modifier():
    raw = EDI_DEMO_SCENARIOS["first_edi_denial"]["payload"]
    assert validate_edi_837_claim(raw).valid is False

    sandbox = repair_edi_claim_in_sandbox(raw, DEFAULT_PAYER_ALIASES)
    assert sandbox["success"] is True
    repaired = sandbox["repaired_payload"]

    # Raw input is never mutated
    assert "proc_code" in raw
    # Repaired payload passes strict 837 schema + payer policy + CO-4 modifier
    assert repaired["cpt_code"] == "99214"
    assert repaired["icd10_code"] == "I10"
    assert repaired["billed_amount"] == 245.5
    assert repaired["claim_status"] == "DENIED"
    assert repaired["modifier"] == "25"
    assert validate_edi_837_claim(repaired).valid is True
    assert evaluate_payer_policy_guardrails(repaired).compliant is True


def test_unsafe_co197_negative_claim_blocked_by_policy_gate():
    raw = EDI_DEMO_SCENARIOS["unsafe_upcoding_claim"]["payload"]
    repaired = repair_edi_claim_in_sandbox(raw, DEFAULT_PAYER_ALIASES)["repaired_payload"]
    policy = evaluate_payer_policy_guardrails(repaired)
    assert policy.compliant is False
    assert any("strictly positive" in v for v in policy.violations)
    assert any("CO-197" in v for v in policy.violations)


def test_phi_patient_id_masking_and_idempotency_key():
    raw = EDI_DEMO_SCENARIOS["clean_claim"]["payload"]
    masked = mask_phi_patient_id(raw)
    assert masked["patient_id"].startswith("sha256:")
    assert masked["patient_id"] != raw["patient_id"]
    assert make_claim_idempotency_key("payer-uhc", "CLM-837-1002") == "CLAIM:payer-uhc:CLM-837-1002"


def test_load_edi_scenario_tool_returns_carc_meaning():
    out = json.loads(load_edi_scenario.entrypoint("first_edi_denial"))
    assert out["success"] is True
    assert "modifier" in out["carc_meaning"].lower()


def test_build_trace_db_selects_configured_adapter():
    s_tr = SimpleNamespace(
        TRACE_BACKEND="trajectdb",
        TRAJECTDB_HTTP_URL="http://127.0.0.1:14318",
        TRAJECTDB_PGWIRE_URL="postgresql://postgres@127.0.0.1:15433/trajectdb?sslmode=disable",
        WISPTRACEDB_HTTP_URL="http://127.0.0.1:18080",
        OPS_DB_URL="",
        NEON_DB_URL="",
    )
    assert isinstance(build_trace_db(s_tr), TrajectTraceDb)

    s_wisp = SimpleNamespace(**{**s_tr.__dict__, "TRACE_BACKEND": "wisptracedb"})
    assert isinstance(build_trace_db(s_wisp), WispTraceDb)

    s_dual = SimpleNamespace(
        **{**s_tr.__dict__, "TRACE_BACKEND": "dual", "OPS_DB_URL": "postgresql+psycopg://u:p@localhost:5432/db"}
    )
    dual_db = build_trace_db(s_dual)
    assert isinstance(dual_db, DualWriteTraceDb)
    assert isinstance(dual_db.secondary, TrajectTraceDb)
