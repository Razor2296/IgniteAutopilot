"""Payment route and status contracts."""

import logging

from backend.processes.conciliacion_pagos import gateway

logger = logging.getLogger(__name__)


def test_payment_status_formatting_is_scoped():
    """Format empty status in the requested language and leave unrelated results unchanged."""
    result = {"runs": []}
    assert gateway.format_result("list_tasks", {}, []) == []
    assert gateway.format_result("reconciliation_status", {"language": "en"}, result)["message"]
    assert gateway.handles("review_123")
    assert not gateway.handles("review_123", desktop=True)
