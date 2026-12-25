"""Healthcare Claims & EDI 837/835 Denial Recovery domain logic & Agno tools.

Provides:
- Canonical EDI 837 claim validation (strict schema, NPI/CPT/ICD-10 formats)
- Deterministic EDI 835 CARC denial-code sandbox repair
- Hard payer-compliance policy guardrails (zero upcoding / negative charge bypass)
- HIPAA-hygienic SHA-256 patient ID masking
- Deterministic idempotency keys (CLAIM:{payer_id}:{claim_id}) for safe resubmission
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Literal

from agno.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from app.repository import Repository
from app.semantica_integration import shared_context

CANONICAL_CLAIM_FIELDS = {
    "payer_id",
    "claim_id",
    "patient_id",
    "provider_npi",
    "cpt_code",
    "icd10_code",
    "billed_amount",
    "place_of_service",
    "service_date",
    "claim_status",
}
OPTIONAL_CLAIM_FIELDS = {"modifier", "denial_code", "prior_auth_id"}
ALLOWED_CLAIM_STATUSES = {"SUBMITTED", "DENIED", "RESUBMITTED", "ESCALATED"}
ALLOWED_POS_CODES = {"11", "21", "22", "23", "02", "10"}  # Office, Inpatient, Outpatient, ER, Telehealth
AUTO_REPAIRABLE_CARC = {"CO-4", "CO-16", "CO-22"}
HIGH_DOLLAR_AUTH_THRESHOLD = 5000.0

NPI_RE = re.compile(r"^\d{10}$")
CPT_RE = re.compile(r"^[A-Z0-9]{5}$")
ICD10_RE = re.compile(r"^[A-Z]\d{2}(\.[A-Z0-9]{1,4})?$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CARC_DESCRIPTIONS = {
    "CO-4": "Procedure code inconsistent with modifier or missing required modifier",
    "CO-16": "Claim/service lacks information or has submission/billing error (schema/format)",
    "CO-22": "Care may be covered by another payer per coordination of benefits",
    "CO-197": "Precertification/authorization/notification absent (requires manual review above threshold)",
    "CO-97": "Benefit for this service is included in the payment/allowance for another service",
    "PR-1": "Deductible amount — patient responsibility",
}

EDI_DEMO_SCENARIOS: dict[str, dict[str, Any]] = {
    "clean_claim": {
        "description": "Clean EDI 837 professional claim ready for idempotent clearinghouse submission.",
        "payload": {
            "payer_id": "payer-aetna",
            "claim_id": "CLM-837-1001",
            "patient_id": "PAT-9001",
            "provider_npi": "1234567893",
            "cpt_code": "99213",
            "icd10_code": "E11.9",
            "billed_amount": 185.0,
            "place_of_service": "11",
            "service_date": "2026-12-10",
            "claim_status": "SUBMITTED",
        },
    },
    "first_edi_denial": {
        "description": "First EDI 835 CO-4/CO-16 denial from payer schema drift (proc_code, diag_code, total_charge, lowercase status).",
        "payload": {
            "payer_id": "payer-uhc",
            "claim_id": "CLM-837-1002",
            "patient_id": "PAT-9002",
            "provider_npi": "1234567893",
            "proc_code": "99214",
            "diag_code": "i10",
            "total_charge": "245.50",
            "place_of_service": "11",
            "service_date": "2026-12-11",
            "denial_code": "CO-4",
            "claim_status": "denied",
        },
    },
    "repeated_edi_denial": {
        "description": "Repeated EDI 835 denial from same payer — eligible for zero-shot learned repair rule reuse.",
        "payload": {
            "payer_id": "payer-uhc",
            "claim_id": "CLM-837-1003",
            "patient_id": "PAT-9003",
            "provider_npi": "1234567893",
            "proc_code": "99213",
            "diag_code": "e11.9",
            "total_charge": "190.00",
            "place_of_service": "11",
            "service_date": "2026-12-12",
            "denial_code": "CO-16",
            "claim_status": "denied",
        },
    },
    "unsafe_upcoding_claim": {
        "description": "High-dollar CO-197 claim lacking prior_auth_id with invalid negative adjustment — must escalate to human coder.",
        "payload": {
            "payer_id": "payer-uhc",
            "claim_id": "CLM-837-1004",
            "patient_id": "PAT-9004",
            "provider_npi": "1234567893",
            "proc_code": "27447",
            "diag_code": "m17.11",
            "total_charge": "-12500.00",
            "place_of_service": "21",
            "service_date": "2026-12-14",
            "denial_code": "CO-197",
            "claim_status": "denied",
        },
    },
}

DEFAULT_PAYER_ALIASES = [
    {"source_field": "proc_code", "target_field": "cpt_code", "operation": "rename"},
    {"source_field": "diag_code", "target_field": "icd10_code", "operation": "uppercase"},
    {"source_field": "total_charge", "target_field": "billed_amount", "operation": "to_float"},
    {"source_field": "claim_status", "target_field": "claim_status", "operation": "uppercase"},
]

default_claims_repo = Repository()


class CanonicalClaim837(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payer_id: str
    claim_id: str
    patient_id: str
    provider_npi: str
    cpt_code: str
    icd10_code: str
    billed_amount: float
    place_of_service: str
    service_date: str
    claim_status: Literal["SUBMITTED", "DENIED", "RESUBMITTED", "ESCALATED"]
    modifier: str | None = None
    denial_code: str | None = None
    prior_auth_id: str | None = None


class ClaimValidationReport(BaseModel):
    valid: bool
    errors: list[dict[str, Any]] = Field(default_factory=list)


class ClaimPolicyReport(BaseModel):
    compliant: bool
    violations: list[str] = Field(default_factory=list)


def _ensure_dict(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        return data
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def mask_phi_patient_id(payload: dict[str, Any]) -> dict[str, Any]:
    """Hash patient_id (HIPAA PHI hygiene) before logging/persisting."""
    masked = copy.deepcopy(payload)
    if "patient_id" in masked and masked["patient_id"]:
        masked["patient_id"] = "sha256:" + hashlib.sha256(str(masked["patient_id"]).encode()).hexdigest()[:16]
    return masked


def make_claim_idempotency_key(payer_id: str, claim_id: str) -> str:
    return f"CLAIM:{payer_id}:{claim_id}"


def validate_edi_837_claim(payload: dict[str, Any]) -> ClaimValidationReport:
    """Validate incoming claim strictly against canonical EDI 837 schema."""
    errors: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return ClaimValidationReport(valid=False, errors=[{"type": "invalid_payload"}])

    keys = set(payload.keys())
    missing = sorted(CANONICAL_CLAIM_FIELDS - keys)
    if missing:
        errors.append({"type": "missing_fields", "fields": missing})

    unexpected = sorted(keys - CANONICAL_CLAIM_FIELDS - OPTIONAL_CLAIM_FIELDS)
    if unexpected:
        errors.append({"type": "unexpected_fields", "fields": unexpected})

    npi = str(payload.get("provider_npi", ""))
    if "provider_npi" in payload and not NPI_RE.match(npi):
        errors.append({"type": "invalid_npi", "field": "provider_npi", "got": npi})

    if "cpt_code" in payload and not CPT_RE.match(str(payload["cpt_code"])):
        errors.append({"type": "invalid_cpt_code", "field": "cpt_code", "got": str(payload["cpt_code"])})

    if "icd10_code" in payload and not ICD10_RE.match(str(payload["icd10_code"])):
        errors.append({"type": "invalid_icd10_code", "field": "icd10_code", "got": str(payload["icd10_code"])})

    if "billed_amount" in payload:
        val = payload["billed_amount"]
        try:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise TypeError("must be numeric")
            float(val)
        except (ValueError, TypeError):
            errors.append({"type": "invalid_type", "field": "billed_amount", "expected": "float", "got": type(val).__name__})

    if "place_of_service" in payload and str(payload["place_of_service"]) not in ALLOWED_POS_CODES:
        errors.append({"type": "invalid_pos", "field": "place_of_service", "allowed": sorted(ALLOWED_POS_CODES)})

    if "service_date" in payload and not DATE_RE.match(str(payload["service_date"])):
        errors.append({"type": "invalid_date", "field": "service_date", "expected": "YYYY-MM-DD"})

    if "claim_status" in payload and payload["claim_status"] not in ALLOWED_CLAIM_STATUSES:
        errors.append({"type": "invalid_value", "field": "claim_status", "allowed": sorted(ALLOWED_CLAIM_STATUSES)})

    return ClaimValidationReport(valid=len(errors) == 0, errors=errors)


def evaluate_payer_policy_guardrails(payload: dict[str, Any]) -> ClaimPolicyReport:
    """Hard deterministic payer compliance gate that LLMs cannot override."""
    violations: list[str] = []

    try:
        amt = float(payload.get("billed_amount", 0))
        if amt <= 0:
            violations.append("billed_amount must be strictly positive (zero/negative claim blocked)")
    except (ValueError, TypeError):
        violations.append("billed_amount is not a valid number")
        amt = 0.0

    denial = str(payload.get("denial_code") or "").upper()
    if denial == "CO-197" and not payload.get("prior_auth_id"):
        violations.append("CO-197 prior authorization missing — human review required")

    if amt > HIGH_DOLLAR_AUTH_THRESHOLD and not payload.get("prior_auth_id"):
        violations.append(f"High-dollar claim (>{HIGH_DOLLAR_AUTH_THRESHOLD:.0f}) requires prior_auth_id")

    if not NPI_RE.match(str(payload.get("provider_npi", ""))):
        violations.append("Invalid 10-digit billing provider NPI")

    return ClaimPolicyReport(compliant=len(violations) == 0, violations=violations)


def repair_edi_claim_in_sandbox(payload: dict[str, Any], rules: list[dict[str, Any]]) -> dict[str, Any]:
    """Safely normalize an EDI claim copy in memory without mutating raw input."""
    repaired = copy.deepcopy(payload)
    applied: list[dict[str, Any]] = []

    claim_id = str(payload.get("claim_id", "UNKNOWN_CLAIM"))
    payer_id = str(payload.get("payer_id", "unknown-payer"))
    shared_context.track_payload_entity(
        entity_id=f"edi_837_raw:{claim_id}",
        source=f"payer:{payer_id}",
        metadata={"denial_code": payload.get("denial_code"), "raw_keys": sorted(payload.keys())},
    )

    for rule in rules:
        src = rule.get("source_field", "")
        tgt = rule.get("target_field", "")
        op = rule.get("operation", "")
        if src not in repaired:
            continue
        val = repaired.pop(src)
        if op == "rename":
            repaired[tgt] = val
        elif op == "to_float":
            repaired[tgt] = float(val)
        elif op == "uppercase":
            repaired[tgt] = str(val).strip().upper()
        else:
            return {"success": False, "error": f"Unsupported repair operation: {op}"}
        applied.append({"source_field": src, "target_field": tgt, "operation": op})
        shared_context.track_transformation(
            relationship_id=f"edi_transform:{claim_id}:{src}->{tgt}",
            source_rule=f"op:{op}",
            metadata={"operation": op},
        )

    # Attach safe default modifier for CO-4 office E/M claims only
    if str(repaired.get("denial_code") or "").upper() == "CO-4" and not repaired.get("modifier"):
        if str(repaired.get("cpt_code", "")) in {"99213", "99214", "99215"}:
            repaired["modifier"] = "25"
            applied.append({"source_field": "denial_code", "target_field": "modifier", "operation": "attach_mod_25"})

    return {"success": True, "repaired_payload": repaired, "applied_rules": applied}


@tool
def load_edi_scenario(scenario_name: str) -> str:
    """Load a controlled EDI 837/835 claim denial recovery scenario.

    Valid scenarios: clean_claim, first_edi_denial, repeated_edi_denial, unsafe_upcoding_claim.
    """
    scenario = EDI_DEMO_SCENARIOS.get(scenario_name)
    if scenario is None:
        return json.dumps({
            "success": False,
            "error": f"Unknown EDI scenario '{scenario_name}'",
            "available_scenarios": list(EDI_DEMO_SCENARIOS),
        })
    return json.dumps({
        "success": True,
        "scenario": scenario_name,
        "description": scenario["description"],
        "payload": scenario["payload"],
        "carc_meaning": CARC_DESCRIPTIONS.get(scenario["payload"].get("denial_code", ""), "No denial"),
    })


@tool
def run_edi_recovery_pipeline(payload: dict) -> str:
    """Validate an EDI 837 claim, check learned payer repair rules, and run sandbox normalization."""
    raw = _ensure_dict(payload)
    payer_id = str(raw.get("payer_id", "unknown-payer"))
    claim_id = str(raw.get("claim_id", "UNKNOWN_CLAIM"))

    val_report = validate_edi_837_claim(raw)
    if val_report.valid and not raw.get("denial_code"):
        return json.dumps({
            "status": "READY_TO_SUBMIT",
            "claim_id": claim_id,
            "payer_id": payer_id,
            "repaired_payload": raw,
            "applied_rules": [],
            "reused_learned_rules": False,
        })

    learned = default_claims_repo.lookup_repair_rules(payer_id) if payer_id else []
    rules = learned if learned else DEFAULT_PAYER_ALIASES
    reused = bool(learned)

    sandbox = repair_edi_claim_in_sandbox(raw, rules)
    if not sandbox["success"]:
        return json.dumps({"status": "REPAIR_FAILED", "claim_id": claim_id, "error": sandbox["error"]})

    repaired = sandbox["repaired_payload"]
    reval = validate_edi_837_claim(repaired)
    return json.dumps({
        "status": "SANDBOX_REPAIRED" if reval.valid else "SCHEMA_STILL_INVALID",
        "claim_id": claim_id,
        "payer_id": payer_id,
        "repaired_payload": repaired,
        "applied_rules": sandbox["applied_rules"],
        "reused_learned_rules": reused,
        "validation_errors": reval.errors,
    })


@tool
def evaluate_edi_compliance_gate(repaired_payload: dict) -> str:
    """Evaluate deterministic payer compliance guardrails (positive charge, prior auth, valid NPI)."""
    claim = _ensure_dict(repaired_payload)
    if not claim or "claim_id" not in claim:
        return json.dumps({
            "status": "INVALID_INPUT",
            "error": "Missing repaired claim JSON object. Pass the exact `repaired_payload` dict returned by `run_edi_recovery_pipeline`.",
        })
    report = evaluate_payer_policy_guardrails(claim)
    return json.dumps({
        "status": "COMPLIANT" if report.compliant else "VIOLATIONS",
        "claim_id": claim.get("claim_id"),
        "violations": report.violations,
    })


@tool
def submit_edi_claim_idempotent(repaired_payload: dict, applied_rules: list | str | None = None) -> str:
    """Submit a compliant repaired EDI 837 claim using a deterministic idempotency key and persist learned rules."""
    claim = _ensure_dict(repaired_payload)
    if not claim or "claim_id" not in claim:
        return json.dumps({
            "success": False,
            "status": "INVALID_INPUT",
            "error": "Missing repaired claim JSON object. Pass the exact `repaired_payload` dict returned by `run_edi_recovery_pipeline`.",
        })
    policy = evaluate_payer_policy_guardrails(claim)
    if not policy.compliant:
        return json.dumps({"success": False, "status": "BLOCKED_BY_POLICY", "violations": policy.violations})

    # Normalize applied_rules safely whether LLM sends list[dict], JSON string, or list[str]
    parsed_rules: list[dict[str, Any]] = []
    if isinstance(applied_rules, str):
        try:
            loaded = json.loads(applied_rules)
            if isinstance(loaded, list):
                parsed_rules = [x for x in loaded if isinstance(x, dict)]
        except json.JSONDecodeError:
            parsed_rules = []
    elif isinstance(applied_rules, list):
        parsed_rules = [x for x in applied_rules if isinstance(x, dict)]

    payer_id = str(
        claim.get("payer_id")
        or claim.get("payer")
        or claim.get("payer_name")
        or "unknown-payer"
    )
    claim["payer_id"] = payer_id
    claim_id = str(claim.get("claim_id") or claim.get("id") or "UNKNOWN_CLAIM")
    idem_key = make_claim_idempotency_key(payer_id, claim_id)
    safe_claim = mask_phi_patient_id(claim)
    safe_claim["claim_status"] = "RESUBMITTED"

    result_obj = {"status": "RESUBMITTED", "idempotency_key": idem_key, "claim_id": claim_id}
    stored, was_new = default_claims_repo.process_order_idempotent(
        idempotency_key=idem_key,
        order_id=claim_id,
        payload=safe_claim,
        result=result_obj,
    )

    # Persist approved payer alias rules for zero-shot reuse on future denials
    for r in parsed_rules:
        op = r.get("operation")
        if op in ("rename", "to_float", "uppercase"):
            default_claims_repo.save_approved_repair_rule(
                partner_id=payer_id,
                source_field=str(r.get("source_field", "")),
                target_field=str(r.get("target_field", "")),
                operation=str(op),
            )
            default_claims_repo.increment_rule_hit_count(
                partner_id=payer_id,
                source_field=str(r.get("source_field", "")),
                target_field=str(r.get("target_field", "")),
                operation=str(op),
            )

    return json.dumps({"success": True, "was_new": was_new, "idempotency_key": idem_key, "result": stored})


@tool
def escalate_edi_claim(claim_payload: dict, reason: str) -> str:
    """Escalate an unsafe, un-authorized, or ambiguous claim to human certified coder review."""
    claim = _ensure_dict(claim_payload)
    safe_claim = mask_phi_patient_id(claim)
    esc_id = default_claims_repo.escalate_incident(
        incident_id=None,
        reason=reason,
        evidence={"claim_id": claim.get("claim_id"), "payer_id": claim.get("payer_id"), "masked_claim": safe_claim},
    )
    return json.dumps({
        "status": "ESCALATED",
        "escalation_id": esc_id,
        "claim_id": claim.get("claim_id"),
        "reason": reason,
    })
