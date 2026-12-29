"""Email notifications through SMTP (Gmail app password by default)."""

import asyncio
import hashlib
import html
import re
import smtplib
import ssl
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from pathlib import Path
from textwrap import shorten

from backend.core.i18n import current_language, tr_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.schemas import ActivityRecord, Risk, RunNotification
from backend.core.settings import SMTP_PASSWORD_ENV, get_secret, get_settings
from backend.processes.registry import CASE_NAMES, DEFAULT_EMAIL_MODULE, EMAIL_RENDERERS, notification_for_module

logger = get_logger("notifier")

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

DATE_FORMATS = module_value("notifier", "date_formats")
"""strftime patterns for the processing day shown next to the process title."""

KPI_METRIC_KEYS = tuple(module_value("notifier", "kpi_metric_keys"))
"""Default process KPI tile keys when a module entry omits kpi_keys."""

MONTH_NAMES = module_value("notifier", "month_names")
"""Short month labels used next to the process title."""

ATTACHMENT_CID_DOMAIN = module_value("notifier", "attachment_cid_domain")
"""Domain used in Content-ID values for downloadable email attachments."""

EMAIL_MODULES = module_value("notifier", "email_modules")
"""Per-module template path, title i18n key and KPI keys for run emails."""

ACTIVITY_EMAIL_TEMPLATE = config_text("templates/activity_email.html")
"""HTML of a notification email ({brand}, {kind}, {title}, {when}, {detail}; values are HTML-escaped)."""

RUN_EMAIL_GENERAL_TEMPLATE = config_text("templates/run_email.html")
"""HTML shell for general Autopilot run notifications."""

RUN_EMAIL_TEMPLATES = {
    DEFAULT_EMAIL_MODULE: RUN_EMAIL_GENERAL_TEMPLATE,
    **{key: renderer.TEMPLATE for key, renderer in EMAIL_RENDERERS.items()},
}
"""HTML bodies keyed by email module id."""

STATUS_PILL_KEYS = module_value("notifier", "status_pill_keys")
"""i18n keys for the compact status pill in the task email."""

STATUS_PILL_COLORS = {state: tuple(colors) for state, colors in module_value("notifier", "status_pill_colors").items()}
"""Foreground/background theme keys for each run state pill."""


def email_task_title(instruction: str, *, use_case: str | None = None) -> str:
    """Use a short introductory sentence when it contains no obvious technical arguments."""
    first = re.split(r"[\n\r]|(?<=[.!?])\s+", instruction.strip(), maxsplit=1)[0].rstrip(".")
    if len(first) > module_value("agent", "email_task_title_chars", use_case=use_case) or re.search(r"__|[\\{}=]", first):
        return ""
    return first


def email_request_excerpt(instruction: str, *, use_case: str | None = None) -> str:
    """Summarize a natural request while keeping inline tool arguments in activity."""
    prefix = re.split(r"\s+(?:[A-Za-z]:[\\/]|[\w]+__\w+|[\w]+\s*=)", instruction, maxsplit=1)[0]
    if re.search(r"__|[\\{}=]", prefix):
        return email_task_title(prefix, use_case=use_case)
    return shorten(prefix.replace("`", ""), width=module_value("agent", "email_request_chars", use_case=use_case), placeholder="…")


def should_email_action(mode: str, risk: Risk, status: str) -> bool:
    """Per-action email policy: 'all', 'none', or 'changes' (anything but a successful read)."""
    if mode == "all":
        return True
    if mode == "none":
        return False
    return risk is not Risk.READ or status != "ok"


def subject_line(text: str, *, use_case: str | None = None) -> str:
    """Subject with the configured prefix (AUTOPILOT_EMAIL_SUBJECT_PREFIX), cut to the subject limit."""
    limit = module_value("notifier", "subject_max_chars", use_case=use_case)
    return f"{get_settings().email_subject_prefix} {text}"[:limit]


def email_theme(*, use_case: str | None = None) -> dict[str, str]:
    """Copy of the configured email palette for template placeholders."""
    theme = module_value("notifier", "email_theme", use_case=use_case)
    return {key: str(value) for key, value in theme.items()}


def resolve_email_module(notification: RunNotification) -> str:
    """Pick the registered email module for this run (explicit field, then payload heuristics)."""
    raw = (notification.module or "").strip()
    if raw in EMAIL_MODULES:
        return raw
    for module, renderer in EMAIL_RENDERERS.items():
        if renderer.matches(notification):
            return module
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


def general_summary_paragraph(language: str, request: str) -> str:
    """Build the general-run summary from the user's request excerpt."""
    text = (request or "").strip()
    if not text:
        return tr_language(language, "run_email_general_summary_empty")
    return tr_language(language, "run_email_general_summary", request=text)


def general_run_metrics(notification: RunNotification) -> dict[str, int]:
    """KPI counts for a general run (actions / succeeded / failed)."""
    ok = max(0, int(notification.actions) - int(notification.failed_actions))
    return {
        "actions": int(notification.actions),
        "ok": ok,
        "failed": int(notification.failed_actions),
    }


def attachment_cid(index: int) -> str:
    """Stable Content-ID for the Nth email attachment."""
    return f"autopilot-file-{index}@{ATTACHMENT_CID_DOMAIN}"


def attachable_files(paths: list[str], *, use_case: str | None = None) -> list[Path]:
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
        if size > min(ATTACHMENT_MAX_BYTES, module_value("notifier", "attachment_max_bytes", use_case=use_case)):
            logger.warning("Skipping oversized email attachment %s (%s bytes)", path.name, size)
            continue
        seen.add(resolved)
        files.append(path)
    return files


def format_email_answer(answer: str, *, theme: dict[str, str] | None = None) -> tuple[str, str]:
    """Render common Markdown blocks with escaped content and a plain-text equivalent."""
    theme = theme or email_theme()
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
    """Card with the formatted agent answer for general runs."""
    _plain, rich = format_email_answer(answer or "", theme=theme)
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


def render_run(notification: RunNotification, when: str, attachment_links: list[str] | None = None,
               ) -> tuple[str, str, str, list[Path]]:
    """Render a compact subject and the module-specific run email (general or registered process)."""
    language = notification.language or current_language()
    module = resolve_email_module(notification)
    use_case = CASE_NAMES.get(module)
    theme = email_theme(use_case=use_case)
    brand = module_value("notifier", "brand_name", use_case=use_case)
    module_config = email_module_config(module)
    kpi_keys = tuple(module_config.get("kpi_keys") or KPI_METRIC_KEYS)
    renderer = EMAIL_RENDERERS.get(module)
    if renderer:
        notification = notification_for_module(module, notification)
    decision = notification.decision_status if renderer else None
    files = attachable_files(renderer.attachment_paths(notification), use_case=use_case) if renderer else []
    links = attachment_links or [path.as_uri() for path in files]
    state = notification.state.value
    answer = notification.answer
    diagnostic = not renderer and any(item.diagnostic(answer) for item in EMAIL_RENDERERS.values() if hasattr(item, "diagnostic"))
    if diagnostic:
        answer = tr_language(language, "run_email_sync_diagnostic")
    if renderer and not decision and state == "done" and renderer.partial(notification):
        state = "partial"
    if not renderer and state == "done" and notification.failed_actions:
        state = "with_errors"
    status = tr_language(language, f"decision_{decision}" if decision else f"run_email_{state}")
    title = process_title(language, module)
    started = notification.process_start if decision else None
    dated = process_datetime_label(language, started.astimezone().strftime("%Y-%m-%d %H:%M") if started else when)
    reference = f"#{notification.process_hash}" if decision and notification.process_hash else ""
    meta = tr_language(language, "decision_start", date=dated) if started else dated
    label = renderer.reference_label(notification, language) if renderer else ""
    batch_chip = (
        f"<span style='display:inline-block;padding:2px 8px;border-radius:6px;background-color:{theme['batch_chip_bg']};"
        f"color:{theme['on_accent']};font-family:Consolas,Courier New,monospace;font-size:12px;font-weight:600'>"
        f"{html.escape(label)}</span>"
        if label else ""
    )
    task = notification.request or notification.task or tr_language(language, "run_email_request_in_activity")
    request_label = tr_language(language, "run_email_request")
    history = tr_language(language, "run_email_history")
    actions = tr_language(language, "run_email_actions", count=notification.actions)
    if notification.failed_actions:
        actions += " · " + tr_language(language, "run_email_failed_actions", count=notification.failed_actions)
    pill_state = state
    if renderer:
        content = renderer.content(notification, language, theme, title, dated)
        pill_state = content.pill_state or state
        title, paragraph, metrics = content.title, content.paragraph, content.metrics
        documents_block, plain_documents = content.documents_html, content.documents_text
        attachment_block = attachment_block_html(language, files, theme, links)
        result_block = ""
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
        if renderer.needs_attention(notification):
            subject_bits.append(tr_language(language, "decision_attention"))
    if state == "partial" or diagnostic:
        subject_bits.insert(0, tr_language(language, "run_email_sync_subject") if diagnostic else status)
    if label and not decision:
        subject_bits.append(label)
    if not decision:
        subject_bits.append(dated.split(",")[0])
    subject = subject_line(" · ".join(subject_bits), use_case=use_case)
    summary_label = tr_language(language, "run_email_summary_label")
    plain_parts = [title, meta, status, when, ""]
    if reference:
        plain_parts.insert(1, reference)
        if label:
            plain_parts.insert(2, label)
    if paragraph:
        plain_parts.extend([summary_label, paragraph, ""])
    if plain_documents:
        plain_parts.extend([tr_language(language, "run_email_documents_label"), plain_documents, ""])
    if not renderer and answer:
        plain_parts.extend([tr_language(language, "run_email_result_label"), answer, ""])
    if not decision:
        plain_parts.extend([request_label, task, "", actions, history])
    plain = "\n".join(plain_parts)
    if files:
        plain += "\n" + tr_language(language, "run_email_attachments_plain", names=", ".join(path.name for path in files))
    fg_key, bg_key = STATUS_PILL_COLORS.get(pill_state, ("header_accent", "status_pill_shell"))
    template = RUN_EMAIL_TEMPLATES.get(module) or RUN_EMAIL_TEMPLATES[DEFAULT_EMAIL_MODULE]
    body = template.format(
        brand=html.escape(brand), status=html.escape(reference if decision else status),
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
        footer_note=html.escape(tr_language(language, "run_email_footer_note", brand=brand)),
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
                   report_sha256: str = "", *, use_case: str | None = None) -> None:
        """Send one message over STARTTLS (blocking; run in a thread).

        Raises:
            OSError: The approved workbook is missing, changed or SMTP is unreachable.
            smtplib.SMTPException: The server refused the message.
        """
        if report_sha256 and len(files) != 1:
            raise OSError("Approved workbook unavailable")
        message = EmailMessage()
        brand = module_value("notifier", "brand_name", use_case=use_case)
        message["From"] = Address(display_name=brand, addr_spec=self.settings.smtp_user)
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
        timeout = module_value("notifier", "smtp_timeout_seconds", use_case=use_case)
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=timeout) as smtp:
            smtp.starttls(context=context)
            smtp.ehlo()
            if "PLAIN" in smtp.esmtp_features.get("auth", "").upper().split():
                smtp.esmtp_features["auth"] = "PLAIN"
            smtp.login(self.settings.smtp_user, get_secret(SMTP_PASSWORD_ENV))
            smtp.send_message(message)

    async def send(self, to: str, subject: str, plain: str, html_body: str | None = None,
                   files: list[str] | list[Path] | None = None, report_sha256: str = "", *, use_case: str | None = None) -> bool:
        """Send an email; returns False (and logs) instead of raising."""
        if not self.configured():
            logger.warning("Email not sent (SMTP not configured): %s", subject[:80])
            return False
        attachments = attachable_files([str(path) for path in (files or [])], use_case=use_case)
        try:
            await asyncio.to_thread(self._send_sync, to, subject, plain, html_body, attachments, report_sha256, use_case=use_case)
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
        module = resolve_email_module(notice) if notice else DEFAULT_EMAIL_MODULE
        renderer = EMAIL_RENDERERS.get(module)
        if renderer and not renderer.should_send(notice):
            return False
        files = attachable_files(notice.files if notice else [], use_case=CASE_NAMES.get(module))
        links = [f"cid:{attachment_cid(index)}" for index, _path in enumerate(files)]
        subject, plain, html_body, files = render_activity(record, attachment_links=links or None)
        return await self.send(self.recipient, subject, plain, html_body, files,
                               report_sha256=notice.report_sha256 if notice else "", use_case=CASE_NAMES.get(module))
