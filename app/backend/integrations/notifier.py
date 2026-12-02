"""Email notifications through SMTP (Gmail app password by default)."""

import asyncio
import html
import re
import smtplib
import ssl
from email.message import EmailMessage

from backend.core.i18n import tr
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

ACTIVITY_EMAIL_TEMPLATE = config_text("templates/activity_email.html")
"""HTML of a notification email ({brand}, {kind}, {title}, {when}, {detail}; values are HTML-escaped)."""

RUN_EMAIL_TEMPLATE = config_text("templates/run_email.html")
"""HTML of the structured task notification."""


def subject_line(text: str) -> str:
    """Subject with the configured prefix (AUTOPILOT_EMAIL_SUBJECT_PREFIX), cut to the subject limit."""
    return f"{get_settings().email_subject_prefix} {text}"[:SUBJECT_MAX_CHARS]


def format_email_answer(answer: str) -> tuple[str, str]:
    """Render common Markdown blocks with escaped content and a plain-text equivalent."""
    plain, rich = [], []
    active_list = ""
    for line in answer.splitlines():
        line = line.strip()
        item = re.match(r"^([-*+]\s+|\d+\.\s+)(.+)$", line)
        list_tag = ("ol" if item[1][0].isdigit() else "ul") if item else ""
        if list_tag != active_list:
            if active_list:
                rich.append(f"</{active_list}>")
            if list_tag:
                rich.append(f"<{list_tag} style='margin:0 0 12px;padding-left:24px'>")
            active_list = list_tag
        if not line:
            plain.append("")
            continue
        value = re.sub(r"^#{1,6}\s+", "", item[2] if item else line)
        escaped = html.escape(value)
        formatted = re.sub(r"\*\*([^*]+)\*\*|`([^`]+)`",
                           lambda match: f"<strong>{match[1]}</strong>" if match[1] else f"<code>{match[2]}</code>", escaped)
        readable = re.sub(r"\*\*([^*]+)\*\*|`([^`]+)`", lambda match: match[1] or match[2], value)
        plain.append((item[1] if item else "") + readable)
        if item:
            rich.append(f"<li>{formatted}</li>")
        else:
            rich.append(f"<p style='margin:0 0 8px'>{formatted}</p>")
    if active_list:
        rich.append(f"</{active_list}>")
    return "\n".join(plain), "".join(rich)


def render_run(notification: RunNotification, when: str) -> tuple[str, str, str]:
    """Render a compact subject and an email that leads with the task result."""
    status = tr(f"run_email_{notification.state.value}")
    task = notification.request or notification.task or tr("run_email_request_in_activity")
    result_label, request_label = tr("run_email_result"), tr("run_email_request")
    history = tr("run_email_history")
    actions = tr("run_email_actions", count=notification.actions)
    if notification.failed_actions:
        actions += " · " + tr("run_email_failed_actions", count=notification.failed_actions)
    plain_answer, rich_answer = format_email_answer(notification.answer)
    subject = subject_line(f"{status} · {notification.task}" if notification.task else status)
    plain = f"{status}\n{when}\n\n{result_label}\n{plain_answer}\n\n{request_label}\n{task}\n\n{actions}\n{history}"
    body = RUN_EMAIL_TEMPLATE.format(
        brand=html.escape(BRAND_NAME), status=html.escape(status), when=html.escape(when),
        result_label=html.escape(result_label), answer=rich_answer, request_label=html.escape(request_label),
        task=html.escape(task), actions=html.escape(actions), history=html.escape(history),
    )
    return subject, plain, body


def render_activity(record: ActivityRecord) -> tuple[str, str, str]:
    """Return (subject, plain text, html) for an activity record."""
    when = record.at.astimezone().strftime("%Y-%m-%d %H:%M")
    if record.kind == "run" and record.run_notification is not None:
        return render_run(record.run_notification, when)
    subject = subject_line(record.title)
    plain = f"{record.title}\n{when} · {record.kind}\n\n{record.detail}".strip()
    body = ACTIVITY_EMAIL_TEMPLATE.format(brand=html.escape(BRAND_NAME), kind=html.escape(record.kind),
                                          title=html.escape(record.title), when=when, detail=html.escape(record.detail))
    return subject, plain, body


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

    def _send_sync(self, to: str, subject: str, plain: str, html_body: str | None) -> None:
        """Send one message over STARTTLS (blocking; run in a thread)."""
        message = EmailMessage()
        message["From"] = f"Ignite Autopilot <{self.settings.smtp_user}>"
        message["To"] = to
        message["Subject"] = subject
        message.set_content(plain)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        context = ssl.create_default_context()
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.starttls(context=context)
            smtp.ehlo()
            if "PLAIN" in smtp.esmtp_features.get("auth", "").upper().split():
                smtp.esmtp_features["auth"] = "PLAIN"
            smtp.login(self.settings.smtp_user, get_secret(SMTP_PASSWORD_ENV))
            smtp.send_message(message)

    async def send(self, to: str, subject: str, plain: str, html_body: str | None = None) -> bool:
        """Send an email; returns False (and logs) instead of raising."""
        if not self.configured():
            logger.warning("Email not sent (SMTP not configured): %s", subject[:80])
            return False
        try:
            await asyncio.to_thread(self._send_sync, to, subject, plain, html_body)
        except smtplib.SMTPAuthenticationError as exc:
            logger.error(
                "Gmail rejected %s's app password (%s): create it while signed in to that account and store it as AUTOPILOT-SMTP-PASSWORD",
                self.settings.smtp_user, exc.smtp_code,
            )
            return False
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("Email to %s failed: %s", to, exc)
            return False
        logger.info("Email sent to %s: %s", to, subject[:80])
        return True

    async def notify(self, record: ActivityRecord) -> bool:
        """Email an activity record to the user."""
        subject, plain, html_body = render_activity(record)
        return await self.send(self.recipient, subject, plain, html_body)
