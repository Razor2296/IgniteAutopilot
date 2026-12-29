"""Per-module configuration (app/config/modules.json + text resources): versioned values, per-machine override with the
same JSON types, failures, and the email server's former hardcoded values now coming from configuration and i18n."""

import json
import logging

import pytest

from backend.core import module_config
from backend.core.i18n import MESSAGES, tr
from backend.core.runtime import data_dir
from backend.core.schemas import RunNotification, RunState
from backend.core.settings import get_settings
from backend.integrations import notifier
from backend.processes.conciliacion_pagos.handler import MODULE_ID
from backend.processes.conciliacion_pagos.schemas import PaymentNotification
from backend.processors import agent
from mcp_servers.business import documents
from mcp_servers.business.conciliacion_pagos import flow_store, payment_inbox, reconciliation
from mcp_servers.business.conciliacion_pagos import tools as payment_tools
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
    assert reconciliation.SCORE_AMOUNT == 50 and "factura" in documents.DOCUMENT_TYPES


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
    assert agent.SYSTEM_PROMPT == module_config.config_text("prompts/shared/agent_system.md") and "{language}" in agent.SYSTEM_PROMPT
    assert "create schema if not exists ignite_flow;" in flow_store.TABLE_SCHEMA_SQL
    assert set(MESSAGES) == {"en", "es"} and MESSAGES["es"]["report_kind_watcher"] == "Avisos automáticos"
    criteria = dict(payment_tools.REPORT_TEXT["en"]["rules"])
    assert criteria["Amount equals an invoice total (tolerance 0.01 or 0.1%)"] == f"+{reconciliation.SCORE_AMOUNT}", \
        "the Criteria sheet quotes the configured scores"
    assert "{" not in json.dumps(payment_tools.REPORT_TEXT["es"]["rules"])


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


@pytest.mark.parametrize("current", [None, 420])
def test_moved_override_keeps_old_and_prefers_current_key(fresh_modules, current):
    """An existing approval reason limit remains effective after configuration migration."""
    override = {"foundry_reconciliation": {"max_decision_reason_chars": 320}}
    if current is not None:
        override["agent"] = {"max_decision_reason_chars": current}
    (data_dir() / module_config.MODULES_FILE).write_text(json.dumps(override), encoding="utf-8")
    assert module_config.module_value("agent", "max_decision_reason_chars") == (current or 320)


def test_case_inheritance_and_machine_precedence(fresh_modules, tmp_path, monkeypatch):
    """Case overrides stay isolated even when a legacy global override targets a moved key."""
    root = tmp_path / "config"
    case = root / "use_cases" / "example"
    case.mkdir(parents=True)
    (root / "modules.json").write_text(json.dumps({"notifier": {"subject_max_chars": 100, "tags": []}}))
    (root / "module_aliases.json").write_text("{}")
    (case / "modules.json").write_text(json.dumps({"notifier": {"subject_max_chars": 60, "private": 1}}))
    monkeypatch.setattr(module_config, "CONFIG_DIR", root)
    value = module_config.module_value
    assert value("notifier", "subject_max_chars", use_case="example") == 60
    assert value("notifier", "subject_max_chars") == 100
    assert value("notifier", "tags", use_case="example") is not value("notifier", "tags")
    with pytest.raises(RuntimeError):
        value("notifier", "private")
    with pytest.raises(RuntimeError):
        value("notifier", "tags", use_case="../example")
    (data_dir() / "modules.json").write_text(json.dumps({"notifier": {"subject_max_chars": 80, "private": 2}}))
    local = data_dir() / "use_cases" / "example"
    local.mkdir(parents=True)
    (local / "modules.json").write_text(json.dumps({"notifier": {"subject_max_chars": 40, "private": False, "bad": 1}}))
    module_config.load_modules.cache_clear()
    assert value("notifier", "subject_max_chars") == 80
    assert value("notifier", "subject_max_chars", use_case="example") == 40
    assert value("notifier", "private", use_case="example") == 2
    with pytest.raises(RuntimeError):
        value("notifier", "bad", use_case="example")
    (case / "modules.json").write_text(json.dumps({"notifier": {"subject_max_chars": True}}))
    module_config.load_modules.cache_clear()
    with pytest.raises(RuntimeError, match="wrong type"):
        module_config.load_modules(use_case="example")


def test_two_cases_render_independently(fresh_modules, monkeypatch, tmp_path):
    """The same renderer selects different limits and brands without changing general mail."""
    root = tmp_path / "settings"
    payment = module_config.CONFIG_DIR / "use_cases" / "conciliacion_pagos" / "modules.json"
    for name, limit in (("conciliacion_pagos", 12), ("example", 18)):
        case = root / "use_cases" / name
        case.mkdir(parents=True)
        values = json.loads(payment.read_text(encoding="utf-8")) if name == payment.parent.name else {"notifier": {}}
        values["notifier"].update(subject_max_chars=limit, brand_name=name)
        (case / "modules.json").write_text(json.dumps(values))
        monkeypatch.setitem(notifier.CASE_NAMES, name, name)
        monkeypatch.setitem(notifier.EMAIL_MODULES, name, notifier.EMAIL_MODULES[notifier.DEFAULT_EMAIL_MODULE])
    for file in ("modules.json", "module_aliases.json"):
        (root / file).write_bytes((module_config.CONFIG_DIR / file).read_bytes())
    monkeypatch.setattr(module_config, "CONFIG_DIR", root)
    for name, limit in (("example", 18), ("conciliacion_pagos", 12), ("example", 18)):
        notice = RunNotification(module=name, state=RunState.DONE, answer="ok", actions=1, failed_actions=0)
        subject, _, body, _ = notifier.render_run(notice, "2026-01-01 12:00")
        assert len(subject) == limit and name in body
    assert len(notifier.subject_line("x" * 500)) == notifier.SUBJECT_MAX_CHARS


def test_case_mail_limits_are_local(fresh_modules, tmp_path):
    """A smaller attachment limit and shorter titles affect only payment notifications."""
    case = "conciliacion_pagos"
    local = data_dir() / "use_cases" / case
    local.mkdir(parents=True)
    settings = {"agent": {"email_task_title_chars": 4, "email_request_chars": 8},
                "notifier": {"attachment_max_bytes": 2}}
    (local / "modules.json").write_text(json.dumps(settings))
    path = tmp_path / "result.xlsx"
    path.write_bytes(b"123")
    assert notifier.attachable_files([str(path)], use_case=case) == []
    assert notifier.attachable_files([str(path)]) == [path]
    assert notifier.email_task_title("Hello", use_case=case) == ""
    assert notifier.email_task_title("Hello") == "Hello"
    assert len(notifier.email_request_excerpt("Review these documents", use_case=case)) <= 8


def test_partial_email_themes_inherit_each_layer(fresh_modules, tmp_path, monkeypatch):
    """Merge individual colors across versioned and machine files without leaking between cases."""
    root = tmp_path / "config"
    case = "conciliacion_pagos"
    folder = root / "use_cases" / case
    folder.mkdir(parents=True)
    for file in ("modules.json", "module_aliases.json"):
        (root / file).write_bytes((module_config.CONFIG_DIR / file).read_bytes())
    defaults = json.loads((root / "modules.json").read_text(encoding="utf-8"))["notifier"]["email_theme"]
    (folder / "modules.json").write_text(json.dumps({"notifier": {"email_theme": {"paragraph": "#112233"}}}))
    (data_dir() / "modules.json").write_text(json.dumps({"notifier": {"email_theme": {"accent": "#445566"}}}))
    local = data_dir() / "use_cases" / case
    local.mkdir(parents=True)
    colors = {"header_accent": "#778899", "warning": False, "unknown": "#000000", "border": ""}
    (local / "modules.json").write_text(json.dumps({"notifier": {"email_theme": colors}}))
    monkeypatch.setattr(module_config, "CONFIG_DIR", root)
    shared = defaults | {"accent": "#445566"}
    assert notifier.email_theme(use_case=case) == shared | {"paragraph": "#112233", "header_accent": "#778899"}
    assert notifier.email_theme() == shared
    notice = PaymentNotification(module=MODULE_ID, decision_status="approved", state=RunState.DONE,
                                 answer="", actions=0, failed_actions=0)
    _, _, body, _ = notifier.render_run(notice, "2026-12-29 10:00")
    assert "#778899" in body and "#112233" in body
    (folder / "modules.json").write_text(json.dumps({"notifier": {"email_theme": {"paragraph": None}}}))
    module_config.load_modules.cache_clear()
    with pytest.raises(RuntimeError, match="invalid notifier.email_theme.paragraph"):
        module_config.load_modules(use_case=case)
