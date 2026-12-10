"""Foundry payment advisory payload, output validation and Neon persistence mapping."""

import json
import logging
from datetime import date

import pytest

from mcp_servers.business import foundry_reconciliation, reconciliation

logger = logging.getLogger(__name__)


def _review_pair():
    """Build a deterministic uncertain pair for isolated contract tests."""
    invoice = reconciliation.Invoice(
        number="FAC-001",
        issued=date(2026, 11, 30),
        issuer="Example Supplier",
        receiver="Example Customer",
        tax_id="20123456789",
        currency="PEN",
        amounts=[125.5],
        source="invoice.pdf [inv-id]",
    )
    payment = reconciliation.Payment(
        amount=125.5,
        paid=date(2026, 11, 30),
        text="bank account 12345678901234",
        reference="FAC-001 transfer 12345678901234",
        direction="egreso",
        source="receipt.pdf [pay-id]",
    )
    return {"invoice": invoice, "payment": payment, "score": 35, "reasons": ["amount", "invoice number"]}


def test_build_cases_minimizes_fields_and_keeps_document_ids_local():
    """Foundry sees only comparison fields and no raw payment text, tax id or local document UUID."""
    cases = foundry_reconciliation.build_cases([_review_pair()], {
        "invoice.pdf [inv-id]": "invoice-uuid",
        "receipt.pdf [pay-id]": "payment-uuid",
    })
    payload = foundry_reconciliation._agent_cases(cases)
    assert payload[0]["case_id"] == "review-1"
    assert payload[0]["invoice"]["counterparty"] == "Example Supplier"
    assert payload[0]["payment"]["reference_contains_invoice_number"] is True
    assert "review_document_id" not in payload[0]
    serialized = json.dumps(payload)
    for private_value in ("invoice-uuid", "payment-uuid", "12345678901234", "20123456789", "bank account"):
        assert private_value not in serialized


def test_synthetic_amount_mismatch_enters_review_and_builds_foundry_case(reconciliation_sql):
    """The E2E review fixture scores into the deterministic review band without becoming an automatic match."""
    invoice = reconciliation.Invoice(
        number="FAC-2026-004", issued=date(2026, 11, 25), issuer="Servicios de Revisión E2E S.A.C.",
        receiver="Cliente E2E Demostración S.A.C.", tax_id="00000000000", currency="PEN", amounts=[500.00],
        source="E2E_LOCAL_FOUNDRY_REVIEW_FACTURA_FAC-2026-004.txt [inv-id]",
    )
    payment = reconciliation.Payment(
        amount=480.00, paid=date(2026, 11, 27), text="Pago parcial de factura FAC-2026-004",
        reference="PAGO-FAC-2026-004", direction="egreso",
        source="neon:autopilot_e2e.e2e_pagos",
    )
    result = reconciliation.reconcile([invoice], [payment], today=date(2026, 11, 30))
    assert result["matched"] == []
    assert len(result["review"]) == 1 and result["review"][0]["score"] == 40
    cases = foundry_reconciliation.build_cases(result["review"], {
        "E2E_LOCAL_FOUNDRY_REVIEW_FACTURA_FAC-2026-004.txt [inv-id]": "invoice-uuid",
    })
    assert foundry_reconciliation._agent_cases(cases)[0]["case_id"] == "review-1"


def test_parse_response_requires_exact_candidate_ids_and_recommendation_values():
    """Only one schema-valid, grounded recommendation per known case is accepted."""
    valid = '{"recommendations":[{"case_id":"review-1","recommendation":"review","confidence":0.7,' \
            '"evidence":["amount matches"],"concerns":["reference incomplete"],"explanation":"Needs a person."}]}'
    parsed = foundry_reconciliation._parse_response(valid, {"review-1"})
    assert parsed[0]["recommendation"] == "review"
    with pytest.raises(ValueError):
        foundry_reconciliation._parse_response(valid.replace("review-1", "unknown"), {"review-1"})
    with pytest.raises(ValueError):
        foundry_reconciliation._parse_response('{"recommendations":[]}', {"review-1"})


def test_parse_response_bounds_long_evidence_and_explanation_without_dropping_case():
    """A chatty agent is safely bounded to the configured output limits while retaining its valid case result."""
    response = {"recommendations": [{
        "case_id": "review-1", "recommendation": "review", "confidence": 0.7,
        "evidence": [f"Evidence item {index}" for index in range(foundry_reconciliation.MAX_EVIDENCE_ITEMS + 1)],
        "concerns": [f"Concern item {index}" for index in range(foundry_reconciliation.MAX_EVIDENCE_ITEMS + 1)],
        "explanation": "x" * (foundry_reconciliation.MAX_EXPLANATION_CHARS + 20),
    }]}
    parsed = foundry_reconciliation._parse_response(json.dumps(response), {"review-1"})[0]
    assert len(parsed["evidence"]) == foundry_reconciliation.MAX_EVIDENCE_ITEMS
    assert len(parsed["concerns"]) == foundry_reconciliation.MAX_EVIDENCE_ITEMS
    assert len(parsed["explanation"]) == foundry_reconciliation.MAX_EXPLANATION_CHARS


def test_results_are_grouped_by_document_without_applying_outcomes():
    """Recommendation metadata maps to its extraction row and remains advisory-only."""
    cases = foundry_reconciliation.build_cases([_review_pair()], {"invoice.pdf [inv-id]": "invoice-uuid"})
    result = {
        "status": "completed",
        "agent": "ignite-orchestrator-agent",
        "generated_at": "2026-11-30T12:00:00+00:00",
        "recommendations": [{
            "case_id": "review-1", "recommendation": "suggested_match", "confidence": 0.9,
            "evidence": ["amount matches"], "concerns": [], "explanation": "Check reference.",
        }],
    }
    saved = foundry_reconciliation.results_by_document(cases, result)
    assert saved["invoice-uuid"]["recommendations"][0]["recommendation"] == "suggested_match"
    assert saved["invoice-uuid"]["status"] == "completed"


def test_review_is_disabled_without_an_explicit_feature_switch(monkeypatch):
    """No remote credential or Foundry call is attempted until the feature is enabled."""
    monkeypatch.setenv(foundry_reconciliation.FOUNDRY_REVIEW_ENABLED_ENV, "false")
    assert foundry_reconciliation.review_candidates([{"case_id": "review-1"}])["status"] == "disabled"
