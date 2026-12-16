"""Email notifications through SMTP (Gmail app password by default)."""

import asyncio
import hashlib
import html
import re
import smtplib
import ssl
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path

from backend.core.i18n import current_language, tr_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.schemas import ActivityRecord, RunNotification
from backend.core.settings import SMTP_PASSWORD_ENV, get_secret, get_settings

logger = get_logger("notifier")

SMTP_TIMEOUT_SECONDS = module_value("notifier", "smtp_timeout_seconds")
"""Timeout of one SMTP session."""

SUBJECT_MAX_CHARS = module_value("notifier", "subject_max_chars")
"""Longest subject line Autopilot sends."""

BRAND_NAME = module_value("notifier", "brand_name")
"""Product name shown in the header of notification emails."""

ATTACHMENT_MAX_BYTES = module_value("notifier", "attachment_max_bytes")
"""Largest file Autopilot attaches to a notification email."""

ATTACHMENT_SUFFIXES = tuple(module_value("notifier", "attachment_suffixes"))
"""File suffixes allowed as notification attachments."""

ATTACHMENT_MIME = {key.lower(): tuple(value) for key, value in module_value("notifier", "attachment_mime").items()}
"""MIME maintype/subtype for each allowed attachment suffix."""

REPORT_PATH_PATTERN = re.compile(module_value("notifier", "report_path_pattern"))
"""Finds reconciliation Excel paths in tool output (`Report:` / `Reporte:`)."""

BATCH_FROM_REPORT_PATTERN = re.compile(module_value("notifier", "batch_from_report_pattern"))
"""Batch / lote id embedded in the reconciliation workbook file name."""

BATCH_FROM_DOCUMENT_PATTERN = re.compile(module_value("notifier", "batch_from_document_pattern"))
"""Batch / lote id embedded in per-document result lines."""

BATCH_FROM_FLOW_PATTERN = re.compile(module_value("notifier", "batch_from_flow_pattern"))
"""Batch id emitted by the shared payment-flow tools."""

DATE_FORMATS = module_value("notifier", "date_formats")
"""strftime patterns for the processing day shown next to the process title."""

SUMMARY_PATTERN = re.compile(module_value("notifier", "summary_pattern"))
"""Captures the main reconciliation summary line and its five counts."""

SUMMARY_METRIC_KEYS = tuple(module_value("notifier", "summary_metric_keys"))
"""Ordered metric keys used to build the one-paragraph email summary."""

KPI_METRIC_KEYS = tuple(module_value("notifier", "kpi_metric_keys"))
"""Default reconciliation KPI tile keys when a module entry omits kpi_keys."""

AZURE_MIRROR_PATTERN = re.compile(module_value("notifier", "azure_mirror_pattern"))
"""Publication state marker emitted by reconciliation tools."""

RECONCILIATION_REVIEW_PATTERN = re.compile(module_value("notifier", "reconciliation_review_pattern"))
"""Owner review notice emitted after saving actionable advice in Neon."""

DOCUMENT_LINE_PATTERN = re.compile(module_value("notifier", "document_line_pattern"))
"""Per-document result markers emitted by the reconciliation summary."""

DOCUMENT_CARD_PATTERNS = {
    kind: re.compile(pattern)
    for kind, pattern in module_value("notifier", "document_card_patterns").items()
}
"""Parsers that turn each document result line into a structured email card."""

DOCUMENT_ACCENTS = module_value("notifier", "document_accents")
"""Card style family for each document-result marker."""

MONTH_NAMES = module_value("notifier", "month_names")
"""Short month labels used next to the process title."""

ATTACHMENT_CID_DOMAIN = module_value("notifier", "attachment_cid_domain")
"""Domain used in Content-ID values for downloadable email attachments."""

EMAIL_THEME = module_value("notifier", "email_theme")
"""Inline colors for the HTML notification templates."""

DEFAULT_EMAIL_MODULE = module_value("notifier", "default_email_module")
"""Email module used when a run is not tagged as reconciliation."""

RECONCILIATION_MODULE = module_value("notifier", "reconciliation_module")
"""Email module id for payment-reconciliation run notifications."""

RECONCILIATION_TOOLS = frozenset(module_value("notifier", "reconciliation_tools"))
"""Tool names that mark a run for the reconciliation email template."""

EMAIL_MODULES = module_value("notifier", "email_modules")
"""Per-module template path, title i18n key and KPI keys for run emails."""

ACTIVITY_EMAIL_TEMPLATE = config_text("templates/activity_email.html")
"""HTML of a notification email ({brand}, {kind}, {title}, {when}, {detail}; values are HTML-escaped)."""

RUN_EMAIL_GENERAL_TEMPLATE = config_text("templates/run_email.html")
"""HTML shell for general Autopilot run notifications."""

RUN_EMAIL_RECONCILIATION_TEMPLATE = config_text("templates/run_email_reconciliation.html")
"""HTML shell for payment-reconciliation run notifications."""

RUN_EMAIL_TEMPLATES = {
    DEFAULT_EMAIL_MODULE: RUN_EMAIL_GENERAL_TEMPLATE,
    RECONCILIATION_MODULE: RUN_EMAIL_RECONCILIATION_TEMPLATE,
}
"""HTML bodies keyed by email module id (`general`, `reconciliation`, …)."""

STATUS_PILL_KEYS = module_value("notifier", "status_pill_keys")
"""i18n keys for the compact status pill in the task email."""

STATUS_PILL_COLORS = {state: tuple(colors) for state, colors in module_value("notifier", "status_pill_colors").items()}
"""Foreground/background theme keys for each run state pill."""


def subject_line(text: str) -> str:
    """Subject with the configured prefix (AUTOPILOT_EMAIL_SUBJECT_PREFIX), cut to the subject limit."""
    return f"{get_settings().email_subject_prefix} {text}"[:SUBJECT_MAX_CHARS]


def email_theme() -> dict[str, str]:
    """Copy of the configured email palette for template placeholders."""
    return {key: str(value) for key, value in EMAIL_THEME.items()}


def extract_report_paths(text: str) -> list[str]:
    """Return unique reconciliation report paths mentioned in tool output."""
    found: list[str] = []
    seen: set[str] = set()
    for match in REPORT_PATH_PATTERN.findall(text or ""):
        path = match.strip().strip("`'\"")
        if path and path not in seen:
            seen.add(path)
            found.append(path)
    return found


def extract_reconciliation_summary(text: str) -> tuple[str, dict[str, int]] | None:
    """Parse the main reconciliation summary line into headline text and counts."""
    match = SUMMARY_PATTERN.search(text or "")
    if match is None or len(SUMMARY_METRIC_KEYS) != 5:
        return None
    metrics = {key: int(match.group(index)) for index, key in enumerate(SUMMARY_METRIC_KEYS, start=2)}
    return match.group(1).rstrip("."), metrics


def extract_document_lines(text: str) -> list[str]:
    """Return the per-document result lines from a reconciliation tool output."""
    return [match.group(0).strip() for match in DOCUMENT_LINE_PATTERN.finditer(text or "")]


def extract_pending_steps(text: str) -> list[str]:
    """Read only known readiness markers from a reconciliation result."""
    matches = re.findall(module_value("notifier", "pending_steps_pattern"), text)
    return [step for step in matches[-1].split(",") if step in ("neon", "foundry", "azure")] if matches else []


def extract_azure_mirror_status(text: str) -> str:
    """Read the final Azure SQL status from successful reconciliation tool output."""
    matches = AZURE_MIRROR_PATTERN.findall(text)
    return matches[-1] if matches else ""


def extract_reconciliation_review_notice(text: str) -> str:
    """Read the review request from a saved reconciliation tool result."""
    matches = RECONCILIATION_REVIEW_PATTERN.findall(text)
    return matches[-1] if matches else ""


def extract_batch_id(text: str = "", paths: list[str] | None = None) -> str:
    """Infer the reconciliation lote / batch id from the report path or tool output."""
    for raw in paths or []:
        match = BATCH_FROM_REPORT_PATTERN.search(Path(raw).name)
        if match:
            return match.group(1).replace("_", "-")
    flow = BATCH_FROM_FLOW_PATTERN.search(text or "")
    if flow:
        return flow.group(1)
    document = BATCH_FROM_DOCUMENT_PATTERN.search(text or "")
    if document:
        return document.group(1)
    return ""


def resolve_email_module(notification: RunNotification) -> str:
    """Pick the registered email module for this run (explicit field, then payload heuristics)."""
    raw = (notification.module or "").strip()
    if raw in EMAIL_MODULES:
        return raw
    if notification.metrics and all(key in notification.metrics for key in SUMMARY_METRIC_KEYS):
        return RECONCILIATION_MODULE
    if notification.documents or notification.batch_id:
        return RECONCILIATION_MODULE
    return DEFAULT_EMAIL_MODULE


def email_module_config(module: str) -> dict[str, object]:
    """Return the modules.json entry for an email module, falling back to the default."""
    config = EMAIL_MODULES.get(module) or EMAIL_MODULES.get(DEFAULT_EMAIL_MODULE) or {}
    return config if isinstance(config, dict) else {}


def process_title(language: str, module: str = "") -> str:
    """User-facing process title for the selected email module."""
    config = email_module_config(module or DEFAULT_EMAIL_MODULE)
    title_key = str(config.get("title_key") or "run_email_general_title")
    return tr_language(language, title_key)


def process_datetime_label(language: str, when: str) -> str:
    """Format the processing day and time shown under the process title."""
    try:
        parsed = datetime.strptime(when, "%Y-%m-%d %H:%M")
    except ValueError:
        logger.debug("Run email datetime %r is not YYYY-MM-DD HH:MM; trying date only", when)
        day = (when or "").split(" ")[0]
        try:
            parsed = datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            logger.warning("Run email datetime %r could not be parsed; showing raw value", when)
            return when
    months = MONTH_NAMES.get(language) or MONTH_NAMES.get("en") or []
    if len(months) == 12:
        return f"{parsed.day:02d} {months[parsed.month - 1]} {parsed.year}, {parsed:%H:%M}"
    fmt = DATE_FORMATS.get(language) or DATE_FORMATS.get("en") or "%Y-%m-%d"
    return parsed.strftime(f"{fmt}, %H:%M")


def parse_document_card(line: str) -> dict[str, str]:
    """Split one reconciliation result line into badge, id, amount and detail fields."""
    marker = line[0] if line else ""
    kind = DOCUMENT_ACCENTS.get(marker, "pending")
    pattern = DOCUMENT_CARD_PATTERNS.get(kind)
    match = pattern.match(line) if pattern is not None else None
    if match is None:
        return {"kind": kind, "id": line, "amount": "", "detail": line, "raw": line}
    data = {key: (value or "").strip() for key, value in match.groupdict().items()}
    data["kind"] = kind
    data["raw"] = line
    return data


def summary_paragraph(language: str, metrics: dict[str, int], fallback: str = "") -> str:
    """Build a one-paragraph summary from reconciliation counts when available."""
    if not metrics or any(key not in metrics for key in SUMMARY_METRIC_KEYS):
        return fallback
    if metrics["matched"] and not any(metrics[key] for key in SUMMARY_METRIC_KEYS if key != "matched"):
        return tr_language(language, "run_email_all_matched", matched=metrics["matched"])
    return tr_language(
        language,
        "run_email_summary_paragraph",
        **{key: int(metrics[key]) for key in SUMMARY_METRIC_KEYS},
    )


def general_summary_paragraph(language: str, request: str) -> str:
    """Build the general-run summary from the user's request excerpt."""
    text = (request or "").strip()
    if not text:
        return tr_language(language, "run_email_general_summary_empty")
    return tr_language(language, "run_email_general_summary", request=text)


def general_run_metrics(notification: RunNotification) -> dict[str, int]:
    """KPI counts for a non-reconciliation run (actions / succeeded / failed)."""
    ok = max(0, int(notification.actions) - int(notification.failed_actions))
    return {
        "actions": int(notification.actions),
        "ok": ok,
        "failed": int(notification.failed_actions),
    }


def attachment_cid(index: int) -> str:
    """Stable Content-ID for the Nth email attachment."""
    return f"autopilot-file-{index}@{ATTACHMENT_CID_DOMAIN}"


def attachable_files(paths: list[str]) -> list[Path]:
    """Keep existing, allowed, size-bounded files that can travel with the email."""
    allowed = {suffix.lower() for suffix in ATTACHMENT_SUFFIXES}
    files: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            path = Path(raw)
            resolved = str(path.resolve())
            if resolved in seen or not path.is_file() or path.suffix.lower() not in allowed:
                continue
            size = path.stat().st_size
        except OSError as exc:
            logger.warning("Could not inspect email attachment %s (%s)", raw, type(exc).__name__)
            continue
        if size > ATTACHMENT_MAX_BYTES:
            logger.warning("Skipping oversized email attachment %s (%s bytes)", path.name, size)
            continue
        seen.add(resolved)
        files.append(path)
    return files


def format_email_answer(answer: str) -> tuple[str, str]:
    """Render common Markdown blocks with escaped content and a plain-text equivalent."""
    theme = email_theme()
    plain, rich = [], []
    active_list = ""
    for line in answer.splitlines():
        line = line.strip()
        item = re.match(r"^([-*+•]\s+|\d+\.\s+)(.+)$", line)
        list_tag = ("ol" if item[1][0].isdigit() else "ul") if item else ""
        if list_tag != active_list:
            if active_list:
                rich.append(f"</{active_list}>")
            if list_tag:
                style = f"margin:0 0 14px;padding:0 0 0 22px;color:{theme['text']}"
                rich.append(f"<{list_tag} style='{style}'>")
            active_list = list_tag
        if not line:
            plain.append("")
            continue
        value = re.sub(r"^#{1,6}\s+", "", item[2] if item else line)
        escaped = html.escape(value)
        formatted = re.sub(
            r"\*\*([^*]+)\*\*|`([^`]+)`",
            lambda match: (
                f"<strong style='color:{theme['header_bg']}'>{match[1]}</strong>"
                if match[1]
                else (
                    "<code style='display:inline-block;padding:1px 7px;border-radius:999px;"
                    f"background:{theme['accent_soft']};color:{theme['accent_deep']};font-size:12px'>{match[2]}</code>"
                )
            ),
            escaped,
        )
        readable = re.sub(r"\*\*([^*]+)\*\*|`([^`]+)`", lambda match: match[1] or match[2], value)
        plain.append((item[1] if item else "") + readable)
        if item:
            rich.append(f"<li style='margin:0 0 8px;padding-left:2px'>{formatted}</li>")
        else:
            rich.append(f"<p style='margin:0 0 10px'>{formatted}</p>")
    if active_list:
        rich.append(f"</{active_list}>")
    return "\n".join(plain), "".join(rich)


def attachment_block_html(language: str, files: list[Path], theme: dict[str, str],
                          links: list[str] | None = None) -> str:
    """Card with a downloadable button for each attached report.

    The file list stays as nested divs inside one table cell so the helper note
    cannot be hoisted above the card by broken nested `<tr>` markup.
    """
    if not files:
        return ""
    label = html.escape(tr_language(language, "run_email_attachment_label"))
    cta = html.escape(tr_language(language, "run_email_attachment_cta"))
    note = html.escape(tr_language(language, "run_email_attachment_note"))
    files_html = []
    for index, path in enumerate(files):
        href = html.escape((links[index] if links and index < len(links) else path.as_uri()), quote=True)
        files_html.append(
            "<div style='margin:0 0 14px'>"
            f"<div style='font-size:14px;font-weight:600;color:{theme['text']};margin:0 0 12px'>"
            f"{html.escape(path.name)}</div>"
            f"<a href='{href}' download='{html.escape(path.name, quote=True)}' "
            f"style='display:inline-block;padding:12px 20px;border-radius:10px;background-color:{theme['accent']};"
            f"color:{theme['on_accent']};text-decoration:none;font-size:13px;font-weight:700;letter-spacing:0.02em'>"
            f"{cta}</a></div>"
        )
    return (
        "<tr><td style='padding:14px 32px 24px'>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
        f"style='background-color:{theme['accent_soft']};border:1px solid {theme['accent_border']};border-radius:16px'>"
        "<tr><td style='padding:20px 22px'>"
        f"<div style='font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;"
        f"color:{theme['accent_deep']};margin:0 0 6px'>{label}</div>"
        f"{''.join(files_html)}"
        f"<div style='margin-top:4px;color:{theme['muted']};font-size:12px;line-height:1.45'>{note}</div>"
        "</td></tr></table></td></tr>"
    )


def summary_block_html(
    language: str,
    metrics: dict[str, int],
    paragraph: str,
    theme: dict[str, str],
    kpi_keys: tuple[str, ...] | None = None,
) -> str:
    """Executive summary paragraph plus colored KPI tiles for the active module."""
    if not paragraph and not metrics:
        return ""
    label = html.escape(tr_language(language, "run_email_summary_label"))
    paragraph_html = (
        f"<p style='margin:0 0 18px;color:{theme['paragraph']};font-size:14px;line-height:1.6'>{html.escape(paragraph)}</p>"
        if paragraph else ""
    )
    keys = kpi_keys if kpi_keys is not None else KPI_METRIC_KEYS
    cells = []
    for key in keys:
        if key not in metrics:
            continue
        cells.append(
            f"<td width='25%' style='background-color:{theme[f'kpi_{key}_bg']};border:1px solid {theme[f'kpi_{key}_border']};"
            f"border-radius:12px;padding:12px 10px;text-align:center;vertical-align:top'>"
            f"<div style='font-size:22px;font-weight:800;color:{theme[f'kpi_{key}_value']};line-height:1.1'>"
            f"{int(metrics[key])}</div>"
            f"<div style='font-size:11px;font-weight:600;color:{theme[f'kpi_{key}_label']};margin-top:4px'>"
            f"{html.escape(tr_language(language, f'run_email_metric_{key}'))}</div></td>"
        )
    kpi_html = (
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
        f"style='border-collapse:separate;border-spacing:8px 0;margin:0 -8px'><tr>{''.join(cells)}</tr></table>"
        if cells else ""
    )
    return (
        "<tr><td style='padding:28px 32px 12px'>"
        f"<div style='font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;"
        f"color:{theme['accent_deep']};margin:0 0 10px'>{label}</div>"
        f"{paragraph_html}{kpi_html}</td></tr>"
    )


def result_block_html(language: str, answer: str, theme: dict[str, str]) -> str:
    """Card with the formatted agent answer for general (non-reconciliation) runs."""
    _plain, rich = format_email_answer(answer or "")
    if not rich.strip():
        return ""
    label = html.escape(tr_language(language, "run_email_result_label"))
    return (
        "<tr><td style='padding:18px 32px 12px'>"
        f"<div style='font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;"
        f"color:{theme['accent_deep']};margin:0 0 10px'>{label}</div>"
        f"<div style='padding:16px 18px;border:1px solid {theme['border']};border-radius:16px;"
        f"background:{theme['result_bg']};overflow-wrap:anywhere;word-break:break-word;color:{theme['text']};"
        f"font-size:14px;line-height:1.55'>{rich}</div></td></tr>"
    )


def header_meta_html(theme: dict[str, str], dated: str, batch_chip: str = "") -> str:
    """Date line under the process title, with an optional lote chip."""
    date_span = f"<span>{html.escape(dated)}</span>"
    if not batch_chip:
        return date_span
    return (
        f"{batch_chip}"
        f"<span style='margin:0 6px;color:{theme['header_dot']}'>•</span>"
        f"{date_span}"
    )


def documents_block_html(language: str, documents: list[str], theme: dict[str, str],
                         batch_id: str = "", process_date: str = "") -> str:
    """Structured cards for every processed document from the reconciliation output."""
    if not documents:
        return ""
    label = html.escape(tr_language(language, "run_email_documents_label"))
    rows = []
    for line in documents:
        card = parse_document_card(line)
        kind = card["kind"]
        badge = html.escape(tr_language(language, f"run_email_doc_badge_{kind}"))
        amount = card.get("amount") or ""
        amount_html = (
            html.escape(tr_language(language, "run_email_amount_prefix", amount=amount, currency=card.get("currency", "")).strip())
            if amount else ""
        )
        if kind == "matched":
            detail = tr_language(
                language, "run_email_doc_matched_detail",
                paid=card.get("paid") or amount, date=card.get("date") or "—", meta=card.get("meta") or "",
            )
        elif kind == "review":
            detail = tr_language(
                language, "run_email_doc_review_detail",
                paid=card.get("paid") or "—", date=card.get("date") or "—", meta=card.get("meta") or "",
            )
        elif kind == "pending":
            detail = tr_language(language, "run_email_doc_pending_detail", detail=card.get("detail") or "—")
        elif kind == "unidentified":
            detail = tr_language(
                language, "run_email_doc_unidentified_detail",
                date=card.get("date") or "—", source=card.get("source") or "—",
            )
        else:
            detail = card.get("raw") or line
        rows.append(
            "<tr><td style='padding-bottom:10px'>"
            f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
            f"style='background-color:{theme[f'doc_{kind}_bg']};border:1px solid {theme[f'doc_{kind}_border']};"
            f"border-left:4px solid {theme[f'doc_{kind}_bar']};border-radius:12px'>"
            "<tr><td style='padding:12px 14px'>"
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
            "<td style='vertical-align:middle'>"
            f"<span style='display:inline-block;padding:2px 8px;border-radius:6px;background-color:{theme[f'doc_{kind}_badge_bg']};"
            f"color:{theme[f'doc_{kind}_badge_fg']};font-size:11px;font-weight:700'>{badge}</span>"
            f"<span style='margin-left:6px;font-weight:700;font-size:13px;color:{theme['header_bg']}'>"
            f"{html.escape(card.get('id') or line)}</span></td>"
            f"<td align='right' style='vertical-align:middle;font-family:Consolas,Courier New,monospace;"
            f"font-size:14px;font-weight:700;color:{theme[f'doc_{kind}_badge_fg']}'>{amount_html}</td>"
            f"</tr><tr><td colspan='2' style='padding-top:6px;font-size:12px;color:{theme['muted']};line-height:1.45'>"
            f"{html.escape(detail)}</td></tr></table></td></tr></table></td></tr>"
        )
    return (
        "<tr><td style='padding:18px 32px 12px'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' style='margin-bottom:12px'>"
        "<tr><td>"
        f"<span style='font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;"
        f"color:{theme['accent_deep']}'>{label}</span></td>"
        "</tr></table>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>{''.join(rows)}</table>"
        "</td></tr>"
    )


def decision_detail(notice: RunNotification, language: str, theme: dict[str, str]) -> tuple[str, str]:
    """Group movements by their stored outcome and currency. Keep data-quality issues separate."""
    lines, blocks = [], []
    labels = {"matched": "run_email_doc_badge_matched" if notice.decision_status == "approved" else "decision_proposed",
              "review": "decision_verify", "pending": "decision_unpaid", "unidentified": "decision_unidentified",
              "not_in_registry": "decision_unregistered", "bank_charge": "decision_bank_charge",
              "no_charge": "decision_no_charge"}
    for outcome, label in labels.items():
        rows = [item for item in notice.items if item.get("outcome") == outcome]
        if not rows:
            continue
        totals: dict[str, Decimal] = {}
        details, cells = [], []
        for row in rows:
            currency = str(row.get("currency") or "")
            raw = row.get("invoice_total") if row.get("invoice_total") is not None else row.get("payment_amount")
            amount = ""
            try:
                number = Decimal(str(raw))
                if number.is_finite():
                    amount = f"{number:,.2f} {currency}".strip()
                    if currency:
                        totals[currency] = totals.get(currency, Decimal(0)) + number
            except InvalidOperation:
                logger.debug("No numeric amount in reconciliation item")
            details.append(" · ".join(str(value) for value in (
                row.get("invoice_number"), amount, row.get("payment_reference"), row.get("payment_date")) if value))
            invoice, reference, date = (html.escape(str(row.get(key) or "")) for key in (
                "invoice_number", "payment_reference", "payment_date"))
            cells.append(
                f"<tr><td style='padding:10px 8px;border-bottom:1px solid {theme['border']};word-break:break-word'>"
                f"<strong>{invoice or reference}</strong>"
                + (f"<div style='color:{theme['muted']};font-size:12px'>{reference}</div>" if invoice and reference else "")
                + f"</td><td align='right' style='padding:10px 8px;border-bottom:1px solid {theme['border']}'>"
                f"<strong>{html.escape(amount)}</strong><div style='color:{theme['muted']};font-size:12px'>{date}</div></td></tr>"
            )
        heading = " · ".join([tr_language(language, label), str(len(rows)),
                              *(f"{value:,.2f} {key}" for key, value in sorted(totals.items()))])
        lines.extend([heading, *details])
        blocks.append(
            f"<div style='padding:10px 8px;background:{theme['request_bg']};font-weight:700'>{html.escape(heading)}</div>"
            f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='table-layout:fixed'>"
            + "".join(cells) + "</table>")
    missing = [item for item in notice.items if item.get("outcome") == "unusable"]
    if missing:
        warning = tr_language(language, "decision_missing", count=len(missing))
        numbers = [str(item["invoice_number"]) for item in missing if item.get("invoice_number")]
        if numbers:
            warning += " " + tr_language(language, "decision_invoices") + " · " + ", ".join(numbers)
        lines.insert(0, warning)
        blocks.insert(0, f"<div style='padding:12px;background:{theme['result_bg']};border-left:4px solid "
                         f"{theme['warning']}'>{html.escape(warning)}</div>")
    body = "".join(f"<tr><td style='padding:8px 32px 16px;color:{theme['paragraph']};font-size:14px'>{block}</td></tr>"
                   for block in blocks)
    return body, "\n".join(lines)


def render_run(notification: RunNotification, when: str, attachment_links: list[str] | None = None,
               ) -> tuple[str, str, str, list[Path]]:
    """Render a compact subject and the module-specific run email (general or reconciliation)."""
    language = notification.language or current_language()
    theme = email_theme()
    module = resolve_email_module(notification)
    module_config = email_module_config(module)
    kpi_keys = tuple(module_config.get("kpi_keys") or KPI_METRIC_KEYS)
    is_reconciliation = module == RECONCILIATION_MODULE
    decision = notification.decision_status if is_reconciliation else None
    files = attachable_files(notification.files) if is_reconciliation and decision in (None, "approved") else []
    links = attachment_links or [path.as_uri() for path in files]
    state = notification.state.value
    answer = notification.answer
    diagnostic = not is_reconciliation and bool(re.search(module_value("notifier", "mirror_log_pattern"), answer or ""))
    if diagnostic:
        answer = tr_language(language, "run_email_sync_diagnostic")
    if is_reconciliation and not decision and state == "done" and (notification.azure_mirror == "pending" or notification.pending_steps):
        state = "partial"
    if not is_reconciliation and state == "done" and notification.failed_actions:
        state = "with_errors"
    status = tr_language(language, f"decision_{decision}" if decision else f"run_email_{state}")
    title = process_title(language, module)
    started = notification.process_start if decision else None
    dated = process_datetime_label(language, started.astimezone().strftime("%Y-%m-%d %H:%M") if started else when)
    reference = f"#{notification.process_hash}" if decision and notification.process_hash else ""
    meta = tr_language(language, "decision_start", date=dated) if started else dated
    batch_chip = (
        f"<span style='display:inline-block;padding:2px 8px;border-radius:6px;background-color:{theme['batch_chip_bg']};"
        f"color:{theme['on_accent']};font-family:Consolas,Courier New,monospace;font-size:12px;font-weight:600'>"
        f"{html.escape(tr_language(language, 'run_email_batch_chip', batch=notification.batch_id))}</span>"
        if is_reconciliation and notification.batch_id else ""
    )
    task = notification.request or notification.task or tr_language(language, "run_email_request_in_activity")
    request_label = tr_language(language, "run_email_request")
    history = tr_language(language, "run_email_history")
    actions = tr_language(language, "run_email_actions", count=notification.actions)
    if notification.failed_actions:
        actions += " · " + tr_language(language, "run_email_failed_actions", count=notification.failed_actions)
    if decision:
        title = tr_language(language, "decision_live" if notification.operational else
                            "decision_review" if notification.advisory else "decision_test")
        message = "review" if notification.advisory and decision != "pending" else decision
        paragraph = tr_language(language, f"decision_{message}_text")
        documents_block, plain_documents = decision_detail(notification, language, theme)
        if decision == "pending" and any(item.get("outcome") == "pending" for item in notification.items) and not any(
                item.get("outcome") in ("matched", "review") for item in notification.items):
            paragraph = tr_language(language, "decision_no_match") + " " + paragraph
        if decision == "approved" and notification.azure_mirror in ("confirmed", "pending"):
            paragraph += " " + tr_language(language, "decision_dashboard_" + notification.azure_mirror)
        if notification.documents and not plain_documents:
            paragraph += " " + tr_language(language, "decision_invoices") + " · " + ", ".join(notification.documents)
        result_block = ""
        attachment_block = attachment_block_html(language, files, theme, links)
        metrics = {}
    elif is_reconciliation:
        metrics = dict(notification.metrics)
        paragraph = summary_paragraph(language, metrics, notification.summary)
        if "neon" in notification.pending_steps:
            paragraph += " " + tr_language(language, "run_email_save_pending")
        elif notification.azure_mirror in ("confirmed", "pending") or "azure" in notification.pending_steps:
            mirror = notification.azure_mirror or "pending"
            paragraph = f"{paragraph} {tr_language(language, f'run_email_azure_mirror_{mirror}')}".strip()
        if "foundry" in notification.pending_steps:
            paragraph += " " + tr_language(language, "run_email_advice_pending")
        if notification.review_notice:
            paragraph += " " + tr_language(language, "run_email_review_needed")
        documents_block = documents_block_html(
            language, notification.documents, theme, notification.batch_id, dated,
        )
        attachment_block = attachment_block_html(language, files, theme, links)
        result_block = ""
        plain_documents = "\n".join(notification.documents)
    else:
        metrics = general_run_metrics(notification)
        paragraph = (
            general_summary_paragraph(language, task) if state == "done"
            else tr_language(language, "run_email_general_summary_request", request=task)
        )
        documents_block = ""
        attachment_block = ""
        if diagnostic:
            paragraph = tr_language(language, "run_email_sync_summary")
        result_block = result_block_html(language, answer, theme)
        plain_documents = ""
    subject_bits = [title]
    if decision:
        subject_bits.extend([status, dated.split(",")[0]])
        if reference:
            subject_bits.append(reference)
        if any(item.get("needs_attention", item.get("outcome") in ("unusable", "review", "not_in_registry")) for item in notification.items):
            subject_bits.append(tr_language(language, "decision_attention"))
    if state == "partial" or diagnostic:
        subject_bits.insert(0, tr_language(language, "run_email_sync_subject") if diagnostic else status)
    if is_reconciliation and notification.batch_id and not decision:
        subject_bits.append(tr_language(language, "run_email_batch_chip", batch=notification.batch_id))
    if not decision:
        subject_bits.append(dated.split(",")[0])
    subject = subject_line(" · ".join(subject_bits))
    summary_label = tr_language(language, "run_email_summary_label")
    plain_parts = [title, meta, status, when, ""]
    if reference:
        plain_parts.insert(1, reference)
        if notification.batch_id:
            plain_parts.insert(2, tr_language(language, "run_email_batch_chip", batch=notification.batch_id))
    if paragraph:
        plain_parts.extend([summary_label, paragraph, ""])
    if plain_documents:
        plain_parts.extend([tr_language(language, "run_email_documents_label"), plain_documents, ""])
    if not is_reconciliation and answer:
        plain_parts.extend([tr_language(language, "run_email_result_label"), answer, ""])
    if not decision:
        plain_parts.extend([request_label, task, "", actions, history])
    plain = "\n".join(plain_parts)
    if files:
        plain += "\n" + tr_language(language, "run_email_attachments_plain", names=", ".join(path.name for path in files))
    pill_state = {"pending": "partial", "confirming": "partial", "rejected": "failed", "approved": "done"}.get(decision, state)
    fg_key, bg_key = STATUS_PILL_COLORS.get(pill_state, ("header_accent", "status_pill_shell"))
    template = RUN_EMAIL_TEMPLATES.get(module) or RUN_EMAIL_TEMPLATES[DEFAULT_EMAIL_MODULE]
    body = template.format(
        brand=html.escape(BRAND_NAME), status=html.escape(reference if decision else status),
        process_title=html.escape(title), process_datetime=html.escape(dated),
        header_meta=header_meta_html(theme, meta, batch_chip), batch_chip=batch_chip,
        request_label=html.escape(request_label), task=html.escape(task),
        actions=html.escape(actions), history=html.escape(history),
        summary_block=summary_block_html(language, metrics, paragraph, theme, kpi_keys),
        documents_block=documents_block, result_block=result_block, attachment_block=attachment_block,
        status_pill=html.escape(status if decision else tr_language(language, STATUS_PILL_KEYS.get(state, "run_email_status_done"))),
        activity_footer=html.escape(f"{status} · {process_datetime_label(language, when)}") if decision else (
            f"<strong style='color:{theme['text']}'>{html.escape(request_label)}:</strong> {html.escape(task)}<br>"
            f"{html.escape(actions)}<br>{html.escape(history)}"
        ),
        status_pill_fg=theme[fg_key], status_pill_bg=theme[bg_key],
        footer_note=html.escape(tr_language(language, "run_email_footer_note", brand=BRAND_NAME)),
        **theme,
    )
    return subject, plain, body, files


def render_activity(record: ActivityRecord, attachment_links: list[str] | None = None,
                    ) -> tuple[str, str, str, list[Path]]:
    """Return (subject, plain text, html, attachable files) for an activity record."""
    when = record.at.astimezone().strftime("%Y-%m-%d %H:%M")
    if record.kind == "run" and record.run_notification is not None:
        return render_run(record.run_notification, when, attachment_links=attachment_links)
    theme = email_theme()
    subject = subject_line(record.title)
    plain = f"{record.title}\n{when} · {record.kind}\n\n{record.detail}".strip()
    body = ACTIVITY_EMAIL_TEMPLATE.format(
        brand=html.escape(BRAND_NAME), kind=html.escape(record.kind),
        title=html.escape(record.title), when=when, detail=html.escape(record.detail),
        **theme,
    )
    return subject, plain, body, []


class EmailNotifier:
    """Sends notification emails; a missing password disables it with a warning."""

    def __init__(self) -> None:
        """Read SMTP settings; the password is resolved lazily from env/Key Vault."""
        self.settings = get_settings()

    @property
    def recipient(self) -> str:
        """Address that receives notifications (the user's own email)."""
        return self.settings.profile.email or self.settings.smtp_user

    def configured(self) -> bool:
        """True when user, recipient and password are all available."""
        return bool(self.settings.smtp_user and self.recipient and get_secret(SMTP_PASSWORD_ENV))

    def _send_sync(self, to: str, subject: str, plain: str, html_body: str | None, files: list[Path],
                   report_sha256: str = "") -> None:
        """Send one message over STARTTLS (blocking; run in a thread).

        Raises:
            OSError: The approved workbook is missing, changed or SMTP is unreachable.
            smtplib.SMTPException: The server refused the message.
        """
        if report_sha256 and len(files) != 1:
            raise OSError("Approved workbook unavailable")
        message = EmailMessage()
        message["From"] = f"Ignite Autopilot <{self.settings.smtp_user}>"
        message["To"] = to
        message["Subject"] = subject
        message.set_content(plain)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        for index, path in enumerate(files):
            maintype, subtype = ATTACHMENT_MIME.get(path.suffix.lower(), ("application", "octet-stream"))
            try:
                data = path.read_bytes()
            except OSError as exc:
                if report_sha256:
                    raise
                logger.warning("Could not read email attachment %s (%s)", path.name, type(exc).__name__)
                continue
            if report_sha256 and hashlib.sha256(data).hexdigest() != report_sha256:
                raise OSError("Approved workbook changed")
            message.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)
            for part in message.iter_attachments():
                if part.get_filename() == path.name and part["Content-ID"] is None:
                    part["Content-ID"] = f"<{attachment_cid(index)}>"
                    break
        context = ssl.create_default_context()
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.starttls(context=context)
            smtp.ehlo()
            if "PLAIN" in smtp.esmtp_features.get("auth", "").upper().split():
                smtp.esmtp_features["auth"] = "PLAIN"
            smtp.login(self.settings.smtp_user, get_secret(SMTP_PASSWORD_ENV))
            smtp.send_message(message)

    async def send(self, to: str, subject: str, plain: str, html_body: str | None = None,
                   files: list[str] | list[Path] | None = None, report_sha256: str = "") -> bool:
        """Send an email; returns False (and logs) instead of raising."""
        if not self.configured():
            logger.warning("Email not sent (SMTP not configured): %s", subject[:80])
            return False
        attachments = attachable_files([str(path) for path in (files or [])])
        try:
            await asyncio.to_thread(self._send_sync, to, subject, plain, html_body, attachments, report_sha256)
        except smtplib.SMTPAuthenticationError as exc:
            logger.error(
                "Gmail rejected %s's app password (%s): create it while signed in to that account and store it as AUTOPILOT-SMTP-PASSWORD",
                self.settings.smtp_user, exc.smtp_code,
            )
            return False
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("Email to %s failed: %s", to, exc)
            return False
        logger.info("Email sent to %s: %s (%s attachment(s))", to, subject[:80], len(attachments))
        return True

    async def notify(self, record: ActivityRecord) -> bool:
        """Email an activity record to the user with downloadable report attachments."""
        notice = record.run_notification
        if notice and resolve_email_module(notice) == RECONCILIATION_MODULE and not notice.decision_status:
            return False
        files = attachable_files(record.run_notification.files if record.run_notification else [])
        links = [f"cid:{attachment_cid(index)}" for index, _path in enumerate(files)]
        subject, plain, html_body, files = render_activity(record, attachment_links=links or None)
        if notice and notice.report_sha256:
            return await self.send(self.recipient, subject, plain, html_body, files, report_sha256=notice.report_sha256)
        return await self.send(self.recipient, subject, plain, html_body, files)
