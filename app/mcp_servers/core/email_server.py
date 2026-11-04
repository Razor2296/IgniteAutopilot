"""Email MCP server (Gmail via IMAP/SMTP with an app password).

`notify_me` writes only to the user (policy: auto). `send_email` reaches third
parties (open world, policy: approval unless "Approve for me").
"""

import email
import imaplib
from email.header import decode_header, make_header

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from backend.core.settings import get_secret, get_settings
from backend.integrations.notifier import EmailNotifier
from mcp_servers.shared.common import setup_server_logging

logger = setup_server_logging("email")

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
"""Annotation of tools that only read the mailbox."""

TO_SELF = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Writing to the user's own inbox (policy: auto)."""

TO_OTHERS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
"""Sending to third parties (policy: external → approval)."""

IMAP_TIMEOUT_SECONDS = 30
"""Timeout of one IMAP session."""

BODY_PREVIEW_CHARS = 6000
"""Characters of a message body returned by read_email."""

server = MCPServer("email", instructions="The user's Gmail: read the inbox, notify the user, send emails.")
notifier = EmailNotifier()


def _decode(value: str | None) -> str:
    """Decode a MIME header into text."""
    return str(make_header(decode_header(value))) if value else ""


def _imap() -> imaplib.IMAP4_SSL:
    """Open an authenticated IMAP session (raises when not configured)."""
    settings = get_settings()
    password = get_secret("AUTOPILOT_SMTP_PASSWORD")
    if not (settings.smtp_user and password):
        raise RuntimeError("Gmail is not configured: set AUTOPILOT_SMTP_USER and the app password secret AUTOPILOT-SMTP-PASSWORD")
    client = imaplib.IMAP4_SSL(settings.imap_host, timeout=IMAP_TIMEOUT_SECONDS)
    client.login(settings.smtp_user, password)
    return client


def _plain_body(message: email.message.Message) -> str:
    """Return the text/plain body of a message (first part found)."""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
        return "(no plain-text body)"
    payload = message.get_payload(decode=True) or b""
    return payload.decode(message.get_content_charset() or "utf-8", errors="replace")


@server.tool(annotations=READ)
def list_inbox(limit: int = 10, unread_only: bool = False) -> str:
    """List the newest inbox messages: uid, date, sender, subject."""
    try:
        client = _imap()
    except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
        return f"Inbox unavailable: {exc}"
    try:
        client.select("INBOX", readonly=True)
        _status, data = client.uid("search", None, "UNSEEN" if unread_only else "ALL")
        uids = data[0].split()[-max(1, min(limit, 50)):]
        rows = []
        for uid in reversed(uids):
            _s, msg_data = client.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            header = email.message_from_bytes(msg_data[0][1])
            rows.append(f"{uid.decode()} | {header.get('Date', '')[:25]} | {_decode(header.get('From'))[:60]} | {_decode(header.get('Subject'))[:120]}")
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("list_inbox failed: %s", exc)
        return f"Inbox read failed: {exc}"
    finally:
        try:
            client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return "\n".join(rows) or "inbox empty"


@server.tool(annotations=READ)
def read_email(uid: str) -> str:
    """Return sender, subject, date and plain body of one message (does not mark it read)."""
    try:
        client = _imap()
    except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
        return f"Inbox unavailable: {exc}"
    try:
        client.select("INBOX", readonly=True)
        _status, msg_data = client.uid("fetch", uid.encode(), "(BODY.PEEK[])")
        if not msg_data or msg_data[0] is None:
            return f"No message with uid {uid}"
        message = email.message_from_bytes(msg_data[0][1])
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("read_email %s failed: %s", uid, exc)
        return f"Read failed: {exc}"
    finally:
        try:
            client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    body = _plain_body(message)[:BODY_PREVIEW_CHARS]
    return f"From: {_decode(message.get('From'))}\nTo: {_decode(message.get('To'))}\nDate: {message.get('Date')}\nSubject: {_decode(message.get('Subject'))}\n\n{body}"


@server.tool(annotations=TO_SELF)
async def notify_me(subject: str, body: str) -> str:
    """Email the user (their own address) a note, reminder or report."""
    ok = await notifier.send(notifier.recipient, f"[Ignite Autopilot] {subject}"[:180], body)
    return "Sent to you." if ok else "Not sent: Gmail is not configured (app password missing)."


@server.tool(annotations=TO_OTHERS)
async def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to any recipient(s), comma-separated."""
    ok = await notifier.send(to, subject[:180], body)
    logger.info("send_email to %s ok=%s", to, ok)
    return f"Sent to {to}." if ok else "Not sent: Gmail is not configured or SMTP failed."


if __name__ == "__main__":
    server.run()
