"""Payment configuration is isolated from shared settings."""

import logging

from backend.core.settings import get_settings
from backend.processes.conciliacion_pagos.settings import payment_settings

logger = logging.getLogger(__name__)


def test_case_settings_keep_existing_environment_names(monkeypatch):
    """The same deployment variables drive the payment handler without adding core fields."""
    monkeypatch.setenv("AUTOPILOT_RECONCILE_TIMES", "08:00;19:00")
    monkeypatch.setenv("AUTOPILOT_FLOW_RETRY_BATCH", "8")
    assert payment_settings().reconcile_times == ["08:00", "19:00"]
    assert payment_settings().flow_retry_batch == 8
    assert not hasattr(get_settings(), "reconcile_times")
