"""Per-module configuration (app/config/modules.json + text resources): versioned values, per-machine override with the
same JSON types, failures, and the email server's former hardcoded values now coming from configuration and i18n."""

import json
import logging

import pytest

from backend.core import module_config
from backend.core.i18n import MESSAGES, tr
from backend.core.paths import data_dir
from backend.core.settings import get_settings
from backend.integrations import notifier
from backend.processors import agent
from mcp_servers.business import documents_server, flow_store, payment_inbox, reconciliation
from mcp_servers.core import email_server

logger = logging.getLogger(__name__)


@pytest.fixture
def fresh_modules():
    """Reload the module table for this test and restore the cached one afterwards."""
    module_config.load_modules.cache_clear()
    yield
    module_config.load_modules.cache_clear()


def test_versioned_values_reach_the_modules(fresh_modules):
    """Module constants hold the versioned modules.json values (numbers, lists, mappings, styles)."""
    assert email_server.IMAP_TIMEOUT_SECONDS == module_config.module_value("email_server", "imap_timeout_seconds")
    assert email_server.ACTIVITY_KINDS == ("watcher", "run", "action")
    assert "font-family" in email_server.REPORT_HTML_STYLE and email_server.REPORT_DETAIL_STYLE.startswith("color:")
    assert reconciliation.SCORE_AMOUNT == 50 and "factura" in documents_server.DOCUMENT_TYPES


def test_user_override_changes_only_known_keys_with_the_same_type(fresh_modules):
    """<data>/modules.json overrides known keys with a value of the same JSON type; anything else is ignored."""
    (data_dir() / module_config.MODULES_FILE).write_text(json.dumps({
        "email_server": {"body_preview_chars": 9000, "imap_timeout_seconds": "fast", "activity_kinds": ["run"], "made_up": 1},
        "notifier": {"brand_name": "ACME Autopilot", "subject_max_chars": True},
        "nope": {"x": 1},
    }), encoding="utf-8")
    assert module_config.module_value("email_server", "body_preview_chars") == 9000
    assert module_config.module_value("email_server", "imap_timeout_seconds") == 30
    assert module_config.module_value("email_server", "activity_kinds") == ["run"]
    assert module_config.module_value("notifier", "brand_name") == "ACME Autopilot"
    assert module_config.module_value("notifier", "subject_max_chars") == 180, "a boolean is not a number"
    with pytest.raises(RuntimeError):
        module_config.module_value("nope", "x")


def test_a_broken_user_override_is_ignored(fresh_modules):
    """An unreadable override never stops Autopilot: the versioned values stay."""
    (data_dir() / module_config.MODULES_FILE).write_text("{not json", encoding="utf-8")
    assert module_config.module_value("email_server", "body_preview_chars") == 6000


def test_missing_key_table_or_resource_fails_loudly(fresh_modules, tmp_path, monkeypatch):
    """An unknown key, a build without modules.json or a missing text resource raises instead of guessing."""
    with pytest.raises(RuntimeError):
        module_config.module_value("email_server", "does_not_exist")
    with pytest.raises(RuntimeError):
        module_config.config_text("prompts/does_not_exist.md")
    monkeypatch.setattr(module_config, "CONFIG_DIR", tmp_path)
    module_config.load_modules.cache_clear()
    with pytest.raises(RuntimeError):
        module_config.load_modules()


def test_long_texts_come_from_their_resource_files():
    """Prompts, engine translations and report texts are config resources; the flow DDL is loaded from dbt."""
    assert agent.SYSTEM_PROMPT == module_config.config_text("prompts/agent_system.md") and "{language}" in agent.SYSTEM_PROMPT
    assert "create schema if not exists ignite_flow;" in flow_store.TABLE_SCHEMA_SQL
    assert set(MESSAGES) == {"en", "es"} and MESSAGES["es"]["report_kind_watcher"] == "Avisos automáticos"
    criteria = dict(documents_server.REPORT_TEXT["en"]["rules"])
    assert criteria["Amount equals an invoice total (tolerance 0.01 or 0.1%)"] == f"+{reconciliation.SCORE_AMOUNT}", \
        "the Criteria sheet quotes the configured scores"
    assert "{" not in json.dumps(documents_server.REPORT_TEXT["es"]["rules"])


def test_notification_email_uses_the_template(monkeypatch):
    """The activity email body is the configured HTML template with escaped values and the configured brand."""
    record = type("R", (), {"title": "<RAM>", "kind": "watcher", "detail": "93%", "at": __import__("datetime").datetime.now()})()
    _subject, _plain, body, files = notifier.render_activity(record)
    assert notifier.BRAND_NAME in body and "&lt;RAM&gt;" in body and "93%" in body and files == []


def test_payment_flow_defaults_to_one_final_email_and_enabled_foundry():
    """The local payment workflow mails only its final run summary and enables the approved advisory integration."""
    config = (module_config.CONFIG_DIR / "autopilot.env").read_text(encoding="utf-8")
    assert "AUTOPILOT_NOTIFY_ACTIVITY=true" in config
    assert "AUTOPILOT_NOTIFY_ACTIONS=none" in config
    assert "AUTOPILOT_FOUNDRY_REVIEW_ENABLED=true" in config


def test_mailbox_and_subject_prefix_come_from_autopilot_env(monkeypatch):
    """The folder and the subject prefix are settings (autopilot.env), shared by the email tools and the payment intake."""
    assert payment_inbox.mailbox() == get_settings().imap_mailbox == "INBOX"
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
        assert email_server.REPORT_HTML_STYLE in rich
