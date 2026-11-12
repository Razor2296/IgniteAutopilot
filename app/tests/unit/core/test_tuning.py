"""Tuning table (app/config/tuning.json): versioned values, per-machine override, failures, and the email server's
former hardcoded values now coming from configuration and i18n."""

import json
import logging

import pytest

from backend.core import tuning as tuning_module
from backend.core.i18n import tr
from backend.core.paths import data_dir
from backend.core.settings import get_settings
from backend.integrations import notifier
from mcp_servers.business import payment_inbox
from mcp_servers.core import email_server

logger = logging.getLogger(__name__)


@pytest.fixture
def fresh_tuning():
    """Reload the tuning table for this test and restore the cached one afterwards."""
    tuning_module.load_tuning.cache_clear()
    yield
    tuning_module.load_tuning.cache_clear()


def test_versioned_values_reach_the_modules(fresh_tuning):
    """Module constants hold the versioned tuning.json values."""
    assert email_server.IMAP_TIMEOUT_SECONDS == tuning_module.tuning("email_server", "imap_timeout_seconds")
    assert email_server.LIST_MAX_MESSAGES == 50 and email_server.REPORT_MAX_HOURS == 24 * 31
    assert notifier.SUBJECT_MAX_CHARS == tuning_module.tuning("notifier", "subject_max_chars")


def test_user_override_changes_only_known_numeric_keys(fresh_tuning):
    """<data>/tuning.json overrides known keys with numbers; unknown keys and non-numbers are ignored."""
    (data_dir() / tuning_module.TUNING_FILE).write_text(json.dumps({
        "email_server": {"body_preview_chars": 9000, "imap_timeout_seconds": "fast", "made_up": 1},
        "nope": {"x": 1},
    }), encoding="utf-8")
    assert tuning_module.tuning("email_server", "body_preview_chars") == 9000
    assert tuning_module.tuning("email_server", "imap_timeout_seconds") == 30
    with pytest.raises(RuntimeError):
        tuning_module.tuning("nope", "x")


def test_a_broken_user_override_is_ignored(fresh_tuning):
    """An unreadable override never stops Autopilot: the versioned values stay."""
    (data_dir() / tuning_module.TUNING_FILE).write_text("{not json", encoding="utf-8")
    assert tuning_module.tuning("email_server", "body_preview_chars") == 6000


def test_missing_key_or_missing_table_fails_loudly(fresh_tuning, tmp_path, monkeypatch):
    """A reference to an unknown key, or a build without tuning.json, raises instead of guessing a value."""
    with pytest.raises(RuntimeError):
        tuning_module.tuning("email_server", "does_not_exist")
    monkeypatch.setattr(tuning_module, "CONFIG_DIR", tmp_path)
    tuning_module.load_tuning.cache_clear()
    with pytest.raises(RuntimeError):
        tuning_module.load_tuning()


def test_mailbox_and_subject_prefix_come_from_autopilot_env(monkeypatch):
    """The folder and the subject prefix are settings (autopilot.env), shared by the email tools and the payment intake."""
    assert payment_inbox.mailbox() == get_settings().imap_mailbox == "INBOX"
    assert notifier.subject_line("Hola").startswith(get_settings().email_subject_prefix + " ")
    monkeypatch.setenv("AUTOPILOT_IMAP_MAILBOX", "Pagos")
    monkeypatch.setenv("AUTOPILOT_EMAIL_SUBJECT_PREFIX", "[ACME]")
    get_settings.cache_clear()
    assert payment_inbox.mailbox() == "Pagos" and notifier.subject_line("x" * 500).startswith("[ACME] ")
    assert len(notifier.subject_line("x" * 500)) == notifier.SUBJECT_MAX_CHARS


def test_activity_report_text_follows_the_user_language(monkeypatch):
    """Report titles and sentences come from i18n (English or Spanish), never from literals in the server."""
    records = [{"at": "2026-11-12T10:00:00+00:00", "kind": "watcher", "title": "RAM 93%", "detail": "x", "meta": "{}"}]
    for language in ("en", "es"):
        monkeypatch.setenv("AUTOPILOT_LANGUAGE", language)
        get_settings.cache_clear()
        plain, rich = email_server.render_report(records, 24, ["watcher"])
        assert plain.startswith(tr("report_header", hours=24, count=1)) and tr("report_kind_watcher") in rich
        empty, _ = email_server.render_report([], 24, ["run"])
        assert empty == tr("report_none", kinds=tr("report_kind_run").lower(), hours=24)
    assert "Automatic alerts" != tr("report_kind_watcher"), "the last loop ran in Spanish"
