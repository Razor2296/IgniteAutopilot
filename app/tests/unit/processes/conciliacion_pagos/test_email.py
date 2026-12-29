"""Payment-specific email presentation tests."""

import logging

import pytest

from backend.core.schemas import RunState
from backend.integrations.notifier import email_theme
from backend.processes.conciliacion_pagos.email import content, parse_document_card
from backend.processes.conciliacion_pagos.schemas import PaymentNotification

logger = logging.getLogger(__name__)


def test_parse_document_card_splits_status_id_and_amount():
    """Document cards expose the status family, identifier and amount separately."""
    matched = parse_document_card("✔ E2E-7B5D2C91-01 (1,917.50) ↔ pago 1,917.50 del 30/11/2026 [alta, 100 pts: monto]")
    pending = parse_document_card("⏳ Pendiente: E2E-7B5D2C91-02 · Proveedor Ficticio · 2,926.40 PEN")
    assert matched["kind"] == "matched" and matched["id"] == "E2E-7B5D2C91-01" and matched["amount"] == "1,917.50"
    assert pending["kind"] == "pending" and pending["id"] == "E2E-7B5D2C91-02" and pending["amount"] == "2,926.40"


@pytest.mark.parametrize("decision, expected", [
    ("pending", "partial"), ("confirming", "partial"), ("approved", "done"), ("rejected", "failed"),
])
def test_payment_renderer_selects_status_style(decision, expected):
    """The payment renderer owns the visual meaning of every payment decision."""
    notice = PaymentNotification(state=RunState.DONE, decision_status=decision, answer="", actions=0, failed_actions=0)
    assert content(notice, "en", email_theme(), "Payments", "Today").pill_state == expected
