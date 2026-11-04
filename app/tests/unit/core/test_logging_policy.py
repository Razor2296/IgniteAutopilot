"""Logging policy: HTTP client request lines (full URLs, possibly with API keys) never reach the logs."""

import logging

from backend.core import logging_setup
from backend.core.logging_setup import QUIET_LOGGERS, configure_logging
from mcp_servers.shared.common import setup_server_logging

logger = logging.getLogger(__name__)


def test_mcp_servers_silence_http_request_lines():
    """MCP servers cap httpx/httpcore at WARNING (Steam sends its key in the query string)."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    setup_server_logging("test")
    assert all(logging.getLogger(name).getEffectiveLevel() >= logging.WARNING for name in QUIET_LOGGERS)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_engine_silences_http_request_lines(monkeypatch):
    """The engine's logging setup applies the same cap."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    root = logging.getLogger()
    before = list(root.handlers)
    monkeypatch.setattr(logging_setup, "_configured", False)
    try:
        configure_logging()
        assert all(logging.getLogger(name).getEffectiveLevel() >= logging.WARNING for name in QUIET_LOGGERS)
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            handler.close()
