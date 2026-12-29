"""Payment-specific email presentation tests."""

import logging

from backend.processes.conciliacion_pagos.email import parse_document_card

logger = logging.getLogger(__name__)


def test_parse_document_card_splits_status_id_and_amount():
    """Document cards expose the status family, identifier and amount separately."""
    matched = parse_document_card("✔ E2E-7B5D2C91-01 (1,917.50) ↔ pago 1,917.50 del 30/11/2026 [alta, 100 pts: monto]")
    pending = parse_document_card("⏳ Pendiente: E2E-7B5D2C91-02 · Proveedor Ficticio · 2,926.40 PEN")
    assert matched["kind"] == "matched" and matched["id"] == "E2E-7B5D2C91-01" and matched["amount"] == "1,917.50"
    assert pending["kind"] == "pending" and pending["id"] == "E2E-7B5D2C91-02" and pending["amount"] == "2,926.40"
