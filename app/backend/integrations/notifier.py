"""Email notifications through SMTP (Gmail app password by default)."""

import asyncio
import html
import smtplib
import ssl
from email.message import EmailMessage

from backend.core.logging_setup import get_logger
from backend.core.schemas import ActivityRecord
from backend.core.settings import SMTP_PASSWORD_ENV, get_secret, get_settings
from backend.core.tuning import tuning

logger = get_logger("notifier")

SMTP_TIMEOUT_SECONDS = tuning("notifier", "smtp_timeout_seconds")
"""Timeout of one SMTP session."""

SUBJECT_MAX_CHARS = tuning("notifier", "subject_max_chars")
"""Longest subject line Autopilot sends."""


def subject_line(text: str) -> str:
    """Subject with the configured prefix (AUTOPILOT_EMAIL_SUBJECT_PREFIX), cut to the subject limit."""
    return f"{get_settings().email_subject_prefix} {text}"[:SUBJECT_MAX_CHARS]


def render_activity(record: ActivityRecord) -> tuple[str, str, str]:
    """Return (subject, plain text, html) for an activity record."""
    subject = subject_line(record.title)
    when = record.at.astimezone().strftime("%Y-%m-%d %H:%M")
    plain = f"{record.title}\n{when} · {record.kind}\n\n{record.detail}".strip()
    body = (
        f"<div style='font-family:Segoe UI,Arial,sans-serif;max-width:640px'>"
        f"<div style='background:#00a884;color:#fff;padding:12px 16px;border-radius:12px 12px 0 0'>"
        f"<b>Ignite Autopilot</b> · {html.escape(record.kind)}</div>"
        f"<div style='border:1px solid #e9edef;border-top:0;padding:16px;border-radius:0 0 12px 12px'>"
        f"<h3 style='margin:0 0 4px'>{html.escape(record.title)}</h3>"
        f"<div style='color:#667781;font-size:12px;margin-bottom:12px'>{when}</div>"
        f"<pre style='white-space:pre-wrap;font-family:inherit;margin:0'>{html.escape(record.detail)}</pre>"
        f"</div></div>"
    )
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
