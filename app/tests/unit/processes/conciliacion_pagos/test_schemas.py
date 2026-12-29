"""Durable payment mail compatibility."""

import json
import logging

from backend.processes import registry
from backend.processes.conciliacion_pagos.handler import MODULE_ID
from backend.processes.conciliacion_pagos.schemas import PaymentNotification

logger = logging.getLogger(__name__)


def test_legacy_queued_decision_keeps_payment_fields():
    """Old, flat decision payloads must survive retry with their original suppression key."""
    payload = {"state": "done", "module": MODULE_ID, "process_hash": "hash", "advisory": True,
               "decision_status": "approved", "answer": "", "actions": 0, "failed_actions": 0,
               "azure_mirror": "pending", "items": [{"outcome": "pending"}]}
    notice = registry.notification(**payload)
    assert isinstance(notice, PaymentNotification)
    assert notice.items == payload["items"] and notice.azure_mirror == "pending"
    policy = registry.delivery_policy(notice, {"case_id": "case"})
    assert json.loads(policy.key) == ["hash", True, "case"]
    assert policy.supersedes == ("pending", "confirming")
