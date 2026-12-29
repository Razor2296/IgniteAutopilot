"""Foundry-backed advisory review of uncertain payment reconciliation candidates."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field, ValidationError

try:
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential
except ImportError:  # The desktop unit-test environment may omit cloud SDKs.
    AIProjectClient = None
    DefaultAzureCredential = None

from backend.core.module_config import config_text, module_value
from backend.tools.guardrails import redact_value
from mcp_servers.business.conciliacion_pagos import flow_store, reconciliation

logger = logging.getLogger(__name__)

PROJECT_ENDPOINT_ENV = "AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT"
"""Foundry project endpoint used by the saved reconciliation agent."""

AGENT_NAME_ENV = "AUTOPILOT_FOUNDRY_RECONCILIATION_AGENT"
"""Saved Foundry agent name dedicated to payment reconciliation review."""

FOUNDRY_REVIEW_ENABLED_ENV = "AUTOPILOT_FOUNDRY_REVIEW_ENABLED"
"""Explicit feature switch for calling the external reconciliation agent."""

MAX_CASES = module_value("foundry_reconciliation", "max_cases", use_case="conciliacion_pagos")
"""Maximum uncertain invoice/payment pairs sent in one model request."""

MAX_DECISION_REASON_CHARS = module_value("agent", "max_decision_reason_chars")
"""Maximum length of a human decision reason retained in Neon."""

MAX_HISTORY_PER_CASE = module_value("foundry_reconciliation", "max_history_per_case", use_case="conciliacion_pagos")
"""Maximum historical Neon outcomes disclosed for one case."""

MAX_EVIDENCE_ITEMS = module_value("foundry_reconciliation", "max_evidence_items", use_case="conciliacion_pagos")
"""Maximum evidence or concern statements accepted from the agent or deterministic matcher."""

MAX_FIELD_CHARS = module_value("foundry_reconciliation", "max_field_chars", use_case="conciliacion_pagos")
"""Maximum characters retained in identifying business fields sent to the agent."""

MAX_CASE_ID_CHARS = module_value("foundry_reconciliation", "max_case_id_chars", use_case="conciliacion_pagos")
"""Maximum candidate id length accepted from the agent."""

MAX_EXPLANATION_CHARS = module_value("foundry_reconciliation", "max_explanation_chars", use_case="conciliacion_pagos")
"""Maximum explanation length accepted from the agent."""

FOUNDRY_TIMEOUT_SECONDS = module_value("foundry_reconciliation", "timeout_seconds", use_case="conciliacion_pagos")
"""Maximum duration for the saved Foundry agent call."""

FOUNDRY_MAX_OUTPUT_TOKENS = module_value("foundry_reconciliation", "max_output_tokens", use_case="conciliacion_pagos")
"""Maximum response size requested from the reconciliation agent."""

SERVICE_NAME = module_value("foundry_reconciliation", "service_name", use_case="conciliacion_pagos")
"""Neon service registry key for this Foundry integration."""

SERVICE_SKU = module_value("foundry_reconciliation", "service_sku", use_case="conciliacion_pagos")
"""Neon metadata label identifying the configured Foundry agent type."""

AUTH_METHOD = module_value("foundry_reconciliation", "auth_method", use_case="conciliacion_pagos")
"""Authentication mechanism used to connect to the Foundry project."""

REQUIRED_ROLE_DEFINITIONS = tuple(module_value("foundry_reconciliation", "required_role_definitions"))
"""Name and Azure role definition id for each data-plane role on the reconciliation project."""

ROLE_SCOPE_TEMPLATE = module_value("foundry_reconciliation", "role_scope_template")
"""Azure scope pattern for those roles. Account and project come from the Foundry endpoint."""

REQUEST_PROMPT = config_text("prompts/conciliacion_pagos/foundry_reconciliation_request.md")
"""User message format sent to the configured existing Foundry agent."""


class CandidateRecommendation(BaseModel):
    """One agent advisory for a deterministic candidate pair."""

    case_id: str = Field(min_length=1, max_length=MAX_CASE_ID_CHARS, description="Candidate identifier from the supplied cases.")
    recommendation: Literal["suggested_match", "review", "no_match"] = Field(
        description="Advisory label; never a final reconciliation decision."
    )
    confidence: float = Field(ge=0, le=1, description="Model confidence between zero and one.")
    evidence: list[str] = Field(default_factory=list, max_length=MAX_EVIDENCE_ITEMS, description="Short evidence items grounded in supplied fields.")
    concerns: list[str] = Field(default_factory=list, max_length=MAX_EVIDENCE_ITEMS, description="Missing or conflicting evidence requiring a person.")
    explanation: str = Field(default="", max_length=MAX_EXPLANATION_CHARS, description="Concise rationale for a human reviewer.")
    next_step: str = Field(default="", max_length=MAX_EXPLANATION_CHARS, description="Specific next action for a human reviewer.")
    history_refs: list[str] = Field(default_factory=list, max_length=MAX_HISTORY_PER_CASE, description="Supplied Neon evidence references used.")


class RecommendationResponse(BaseModel):
    """Validated response returned by the saved reconciliation agent."""

    recommendations: list[CandidateRecommendation] = Field(description="One advisory for each supplied candidate pair.")


def outcome_items(result: dict[str, list[Any]]) -> dict[str, dict[str, Any]]:
    """Index review, matched and unmatched evidence with the same keys used in Excel."""
    items = {}
    for outcome in ("review", "pending", "unidentified", "matched"):
        for index, item in enumerate(result.get(outcome, []), start=1):
            pair = item if isinstance(item, dict) else {"invoice" if outcome == "pending" else "payment": item}
            items[f"{outcome}-{index}"] = {**pair, "outcome": outcome}
    return items


def review_requests(result: dict[str, list[Any]], foundry: dict[str, Any]) -> dict[str, Any]:
    """Select actionable advice and record the dbt outcome that prompted the request."""
    if foundry.get("status") != "completed":
        return {}
    items = outcome_items(result)
    requests = {}
    for recommendation in foundry.get("recommendations", []):
        case_id = recommendation["case_id"]
        item = items.get(case_id)
        if not item or item["outcome"] == "matched":
            continue
        invoice = item.get("invoice")
        requests[case_id] = {
            "dbt_outcome": item["outcome"],
            "dbt_reasons": item.get("reasons", []),
            "invoice_number": invoice.number if invoice else "",
            "agent": foundry.get("agent", ""),
            "suggestion": recommendation,
        }
    return redact_value(requests)


def build_cases(review_pairs: list[dict[str, Any]], labels: dict[str, str]) -> list[dict[str, Any]]:
    """Build Foundry cases for callers supplying review pairs."""
    return build_outcome_cases({"review": review_pairs}, labels)


def build_outcome_cases(result: dict[str, list[Any]], labels: dict[str, str]) -> list[dict[str, Any]]:
    """Build bounded advice inputs, prioritizing unresolved outcomes and sampling matches."""
    items = outcome_items(result)
    matched_case = next((key for key, pair in items.items() if pair["outcome"] == "matched"), "")
    selected = list(items)[:MAX_CASES]
    if matched_case and matched_case not in selected and MAX_CASES > 1:
        selected[-1] = matched_case
    cases = []
    for case_id in selected:
        pair = items[case_id]
        invoice, payment = pair.get("invoice"), pair.get("payment")
        if invoice is None and payment is None:
            continue
        invoice_number = invoice.number.strip() if invoice else ""
        case = {
            "case_id": case_id,
            "outcome": pair["outcome"],
            "review_document_id": (labels.get(str(invoice.source), "") if invoice else "")
                                  or (labels.get(str(payment.source), "") if payment else ""),
            "deterministic_score": int(pair.get("score", 0)),
            "deterministic_reasons": [str(reason)[:MAX_FIELD_CHARS] for reason in pair.get("reasons", [])[:MAX_EVIDENCE_ITEMS]],
        }
        case["history_keys"] = {
            "case_id": case_id,
            "invoice_document_id": labels.get(str(invoice.source)) if invoice else None,
            "invoice_sha256": invoice.document_sha if invoice else "",
            "payment_document_id": labels.get(str(payment.source)) if payment else None,
            "payment_sha256": payment.document_sha.partition(":")[0] if payment else "",
            "payment_identity": reconciliation.payment_identity(payment) if payment else "",
        }
        if invoice:
            case["invoice"] = {
                "number": invoice.number[:MAX_FIELD_CHARS], "amount": round(invoice.total, 2),
                "currency": invoice.currency, "date": invoice.issued.isoformat() if invoice.issued else "",
                "counterparty": invoice.issuer[:MAX_FIELD_CHARS],
            }
        if payment:
            case["payment"] = {
                "amount": round(payment.amount, 2), "currency": payment.currency,
                "date": payment.paid.isoformat() if payment.paid else "",
                "reference_contains_invoice_number": bool(invoice_number and invoice_number.casefold() in (payment.reference or "").casefold()),
            }
        cases.append(case)
    return cases


def attach_neon_history(cases: list[dict[str, Any]], conn: psycopg.Connection | None = None) -> None:
    """Attach scoped, minimized Neon observations for an operational run."""
    if not _review_enabled():
        return
    by_case = {case["case_id"]: case for case in cases if "history_keys" in case}
    keys = [case["history_keys"] for case in by_case.values()
            if any(case["history_keys"][key] for key in ("invoice_document_id", "invoice_sha256", "payment_document_id", "payment_sha256"))]
    if not keys:
        return
    try:
        if conn is None:
            with flow_store.connect(read_only=True) as reader:
                rows = flow_store.advisory_history(reader, keys, MAX_HISTORY_PER_CASE)
        else:
            with conn.transaction():
                rows = flow_store.advisory_history(conn, keys, MAX_HISTORY_PER_CASE)
    except (psycopg.Error, RuntimeError) as exc:
        logger.warning("Foundry advice continues without Neon history (%s)", type(exc).__name__)
        for case in by_case.values():
            case["neon_history_status"] = "unavailable"
        return
    for case in by_case.values():
        case["neon_history_status"] = "no_prior_outcomes"
    for row in rows:
        case = by_case[row["case_id"]]
        entries = case.setdefault("neon_history", [])
        entries.append({
            "ref": f"neon-{len(entries) + 1}", "outcome": row["outcome"],
            "date": str(row["finished_on"] or ""), "score": row["score"],
            "superseded": row["superseded"], "same_payment": row["payment_matches"],
        })
        case["neon_history_status"] = "available"


def _parse_response(output_text: str, case_ids: set[str]) -> list[dict[str, Any]]:
    """Parse and validate JSON output, rejecting recommendations for unknown cases.

    Raises:
        ValueError: Foundry returned invalid JSON or recommendations that do not match the supplied candidates.
    """
    text = (output_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("Foundry reconciliation response was not valid JSON")
        raise ValueError("Foundry returned invalid JSON") from exc
    recommendations = payload.get("recommendations") if isinstance(payload, dict) else None
    if isinstance(recommendations, list):
        for item in recommendations:
            if not isinstance(item, dict):
                continue
            for field in ("evidence", "concerns"):
                values = item.get(field)
                if isinstance(values, list):
                    item[field] = [value[:MAX_FIELD_CHARS] if isinstance(value, str) else value
                                   for value in values[:MAX_EVIDENCE_ITEMS]]
            for field in ("explanation", "next_step"):
                if isinstance(item.get(field), str):
                    item[field] = item[field][:MAX_EXPLANATION_CHARS]
            if isinstance(item.get("history_refs"), list):
                item["history_refs"] = item["history_refs"][:MAX_HISTORY_PER_CASE]
    parsed = RecommendationResponse.model_validate(payload)
    if any(item.case_id not in case_ids for item in parsed.recommendations):
        raise ValueError("Foundry returned an unknown candidate identifier")
    actual_ids = [item.case_id for item in parsed.recommendations]
    if len(actual_ids) != len(set(actual_ids)) or set(actual_ids) != case_ids:
        raise ValueError("Foundry did not return exactly one recommendation per candidate")
    return [item.model_dump(mode="json") for item in parsed.recommendations]


def _agent_cases(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove local-only document identifiers before sending cases to Foundry."""
    return [{key: value for key, value in case.items() if key not in ("review_document_id", "history_keys")} for case in cases]


def service_metadata() -> dict[str, Any]:
    """Return non-secret Foundry service metadata for Neon inventory."""
    return {
        "service_name": SERVICE_NAME,
        "resource_id": "",
        "region": "",
        "sku": SERVICE_SKU,
        "configuration": {
            "project_endpoint": os.getenv(PROJECT_ENDPOINT_ENV, "").strip(),
            "agent": os.getenv(AGENT_NAME_ENV, "").strip(),
            "authentication": AUTH_METHOD,
            "required_roles": [item["name"] for item in REQUIRED_ROLE_DEFINITIONS],
            "role_scope_template": ROLE_SCOPE_TEMPLATE,
            "advisory_only": True,
            "enabled": os.getenv(FOUNDRY_REVIEW_ENABLED_ENV, "false").strip().lower() in {"1", "true", "yes", "on"},
        },
    }


def _review_enabled() -> bool:
    """Return whether the owner explicitly enabled the external advisory call."""
    return os.getenv(FOUNDRY_REVIEW_ENABLED_ENV, "false").strip().lower() in {"1", "true", "yes", "on"}


def review_candidates(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Call the configured saved Foundry agent; return advisory metadata without affecting reconciliation."""
    if not cases:
        return {"status": "not_applicable", "recommendations": [], "agent": ""}
    if not _review_enabled():
        return {"status": "disabled", "recommendations": [], "agent": os.getenv(AGENT_NAME_ENV, "").strip()}
    endpoint = os.getenv(PROJECT_ENDPOINT_ENV, "").strip()
    agent_name = os.getenv(AGENT_NAME_ENV, "").strip()
    if not endpoint or not agent_name:
        return {"status": "not_configured", "recommendations": [], "agent": agent_name}
    if AIProjectClient is None or DefaultAzureCredential is None:
        logger.warning("Foundry reconciliation SDK is unavailable in this runtime")
        return {"status": "error", "agent": agent_name, "recommendations": [], "error": "sdk_unavailable"}

    credential = None
    client = None
    openai_client = None
    conversation = None
    try:
        credential = DefaultAzureCredential()
        client = AIProjectClient(endpoint=endpoint, credential=credential)
        openai_client = client.get_openai_client()
        conversation = openai_client.conversations.create()
        request = REQUEST_PROMPT.replace("{{cases}}", json.dumps(_agent_cases(cases), ensure_ascii=False))
        response = openai_client.responses.create(
            input=request,
            conversation=conversation.id,
            timeout=FOUNDRY_TIMEOUT_SECONDS,
            max_output_tokens=FOUNDRY_MAX_OUTPUT_TOKENS,
            extra_body={"agent_reference": {"name": agent_name, "type": "agent_reference"}},
        )
        recommendations = _parse_response(response.output_text or "", {case["case_id"] for case in cases})
        paired_ids = {case["case_id"] for case in cases if case.get("invoice") and case.get("payment")}
        if any(item["recommendation"] == "suggested_match" and item["case_id"] not in paired_ids for item in recommendations):
            raise ValueError("Foundry suggested a match without evidence for both sides")
        history_refs = {case["case_id"]: {item["ref"] for item in case.get("neon_history", [])} for case in cases}
        for item in recommendations:
            item["history_refs"] = list(dict.fromkeys(ref for ref in item["history_refs"] if ref in history_refs[item["case_id"]]))
        return {
            "status": "completed",
            "agent": agent_name,
            "recommendations": recommendations,
            "neon_context": {case["case_id"]: {"status": case.get("neon_history_status", "not_requested"),
                                                   "history": case.get("neon_history", [])} for case in cases},
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    except (ValidationError, ValueError, OSError) as exc:
        details = json.dumps(exc.errors(include_input=False, include_url=False), ensure_ascii=True) if isinstance(exc, ValidationError) else str(exc)
        logger.warning("Foundry reconciliation response rejected (%s): %s", type(exc).__name__, details)
        return {"status": "error", "agent": agent_name, "recommendations": [], "error": type(exc).__name__}
    except Exception as exc:
        logger.warning("Foundry reconciliation call failed (%s)", type(exc).__name__)
        return {"status": "error", "agent": agent_name, "recommendations": [], "error": type(exc).__name__}
    finally:
        if conversation is not None and openai_client is not None:
            try:
                openai_client.conversations.delete(conversation_id=conversation.id)
            except Exception as exc:
                logger.warning("Foundry conversation cleanup failed (%s)", type(exc).__name__)
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                logger.warning("Foundry client cleanup failed (%s)", type(exc).__name__)
        if credential is not None:
            try:
                credential.close()
            except Exception as exc:
                logger.warning("Foundry credential cleanup failed (%s)", type(exc).__name__)


def results_by_document(cases: list[dict[str, Any]], result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Group the advisory result by extracted invoice so it can be stored in Neon."""
    recommendations = {item["case_id"]: item for item in result.get("recommendations", [])}
    grouped: dict[str, dict[str, Any]] = {}
    for case in cases:
        document_id = str(case.get("review_document_id") or "")
        if not document_id:
            continue
        record = grouped.setdefault(document_id, {
            "status": result.get("status", "error"),
            "agent": result.get("agent", ""),
            "generated_at": result.get("generated_at", datetime.now(timezone.utc).isoformat()),
            "recommendations": [],
            "neon_context": {},
        })
        if case["case_id"] in recommendations:
            record["recommendations"].append(recommendations[case["case_id"]])
        context = result.get("neon_context", {}).get(case["case_id"])
        if context:
            record["neon_context"][case["case_id"]] = context
        if result.get("error"):
            grouped[document_id]["error"] = str(result["error"])
    return grouped
