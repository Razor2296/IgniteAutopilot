"""Email MCP server (Gmail via IMAP/SMTP with an app password).

`notify_me` writes only to the user (policy: auto). `send_email` reaches third
parties (open world, policy: approval unless "Approve for me"). Watcher alerts are
not emailed automatically: `activity_report` reads them from the activity log and
`send_activity_report` emails them to the user on demand.
"""

import email
import html
import imaplib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.i18n import tr
from backend.core.module_config import module_value
from backend.core.runtime import data_dir
from backend.core.settings import SMTP_PASSWORD_ENV, get_secret, get_settings
from backend.integrations.notifier import SUBJECT_MAX_CHARS, EmailNotifier, subject_line
from mcp_servers.shared.common import setup_server_logging

logger = setup_server_logging("email")

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
"""Annotation of tools that only read the mailbox."""

READ_LOCAL = ToolAnnotations(read_only_hint=True)
"""Reading Autopilot's own activity log."""

TO_SELF = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Writing to the user's own inbox (policy: auto)."""

TO_OTHERS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
"""Sending to third parties (policy: external → approval)."""

IMAP_TIMEOUT_SECONDS = module_value("email_server", "imap_timeout_seconds")
"""Timeout of one IMAP session."""

BODY_PREVIEW_CHARS = module_value("email_server", "body_preview_chars")
"""Characters of a message body returned by read_email."""

REPORT_MAX_RECORDS = module_value("email_server", "report_max_records")
"""Most activity records included in one report."""

REPORT_DETAIL_CHARS = module_value("email_server", "report_detail_chars")
"""Characters of each record's detail shown in a report."""

LIST_MAX_MESSAGES = module_value("email_server", "list_max_messages")
"""Most messages list_inbox returns."""

REPORT_MAX_HOURS = module_value("email_server", "report_max_hours")
"""Longest period an activity report covers."""

ACTIVITY_KINDS = tuple(module_value("email_server", "activity_kinds"))
"""Record kinds a report can include; their section titles are the i18n keys `report_kind_<kind>`."""

REPORT_HTML_STYLE = module_value("email_server", "report_html_style")
"""Inline style of the report email (inline CSS: mail clients drop <style> blocks)."""

REPORT_DETAIL_STYLE = module_value("email_server", "report_detail_style")
"""Inline style of each record's detail in the report email."""

server = MCPServer("email", instructions="The user's Gmail: read the inbox, notify the user, send emails.")
notifier = EmailNotifier()


def _decode(value: str | None) -> str:
    """Decode a MIME header into text."""
    return str(make_header(decode_header(value))) if value else ""


def _imap() -> imaplib.IMAP4_SSL:
    """Open an authenticated IMAP session (raises when not configured)."""
    settings = get_settings()
    password = get_secret(SMTP_PASSWORD_ENV)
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


def _logout(client: imaplib.IMAP4_SSL) -> None:
    """Close an IMAP session; a failing logout is logged, never raised."""
    try:
        client.logout()
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.debug("IMAP logout failed: %s", exc)


@server.tool(annotations=READ)
def list_inbox(limit: int = 10, unread_only: bool = False) -> str:
    """List the newest inbox messages: uid, date, sender, subject."""
    try:
        client = _imap()
    except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
        logger.warning("Inbox unavailable: %s", exc)
        return f"Inbox unavailable: {exc}"
    try:
        client.select(get_settings().imap_mailbox, readonly=True)
        _status, data = client.uid("search", None, "UNSEEN" if unread_only else "ALL")
        uids = data[0].split()[-max(1, min(limit, LIST_MAX_MESSAGES)):]
        rows = []
        for uid in reversed(uids):
            _s, msg_data = client.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            header = email.message_from_bytes(msg_data[0][1])
            rows.append(f"{uid.decode()} | {header.get('Date', '')[:25]} | {_decode(header.get('From'))[:60]} | {_decode(header.get('Subject'))[:120]}")
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("list_inbox failed: %s", exc)
        return f"Inbox read failed: {exc}"
    finally:
        _logout(client)
    return "\n".join(rows) or "inbox empty"


@server.tool(annotations=READ)
def read_email(uid: str) -> str:
    """Return sender, subject, date and plain body of one message (does not mark it read)."""
    try:
        client = _imap()
    except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
        logger.warning("Inbox unavailable: %s", exc)
        return f"Inbox unavailable: {exc}"
    try:
        client.select(get_settings().imap_mailbox, readonly=True)
        _status, msg_data = client.uid("fetch", uid.encode(), "(BODY.PEEK[])")
        if not msg_data or msg_data[0] is None:
            return f"No message with uid {uid}"
        message = email.message_from_bytes(msg_data[0][1])
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("read_email %s failed: %s", uid, exc)
        return f"Read failed: {exc}"
    finally:
        _logout(client)
    body = _plain_body(message)[:BODY_PREVIEW_CHARS]
    return f"From: {_decode(message.get('From'))}\nTo: {_decode(message.get('To'))}\nDate: {message.get('Date')}\nSubject: {_decode(message.get('Subject'))}\n\n{body}"


@server.tool(annotations=TO_SELF)
async def notify_me(subject: str, body: str) -> str:
    """Email the user (their own address) a note, reminder or report."""
    ok = await notifier.send(notifier.recipient, subject_line(subject), body)
    return "Sent to you." if ok else "Not sent: Gmail is not configured (app password missing)."


def load_activity(hours: int, kinds: list[str]) -> list[dict[str, str]]:
    """Read activity records of `kinds` from the last `hours` (read-only, newest first)."""
    since = (datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, REPORT_MAX_HOURS)))).isoformat()
    marks = ",".join("?" for _ in kinds)
    path = data_dir() / "activity.db"
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as conn:
            rows = conn.execute(
                f"select at, kind, title, detail, meta from activity where kind in ({marks}) and at >= ? order by id desc limit ?",  # noqa: S608 - placeholders only
                (*kinds, since, REPORT_MAX_RECORDS),
            ).fetchall()
    except sqlite3.Error as exc:
        logger.error("Activity log not readable: %s", exc)
        raise ToolError(f"The activity log could not be read: {exc}") from exc
    return [{"at": r[0], "kind": r[1], "title": r[2], "detail": r[3], "meta": r[4]} for r in rows]


def _when(iso: str) -> str:
    """Local 'DD/MM HH:MM' of an ISO timestamp."""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d/%m %H:%M")
    except ValueError:
        logger.debug("Unreadable activity timestamp %r", iso)
        return iso[:16]


def _parse_kinds(kinds: str) -> list[str]:
    """Validate a comma-separated list of record kinds."""
    chosen = [k.strip() for k in kinds.split(",") if k.strip()] or ["watcher"]
    unknown = [k for k in chosen if k not in ACTIVITY_KINDS]
    if unknown:
        raise ToolError(f"Unknown kinds: {', '.join(unknown)}. Use: {', '.join(ACTIVITY_KINDS)}.")
    return chosen


def kind_title(kind: str) -> str:
    """Section title of a record kind in the user's language."""
    return tr(f"report_kind_{kind}")


def render_report(records: list[dict[str, str]], hours: int, kinds: list[str]) -> tuple[str, str]:
    """Return (plain text, HTML) of an activity report grouped by kind, in the user's language."""
    if not records:
        text = tr("report_none", kinds=", ".join(kind_title(k).lower() for k in kinds), hours=hours)
        return text, f"<p>{html.escape(text)}</p>"
    plain, rich = [tr("report_header", hours=hours, count=len(records))], []
    for kind in kinds:
        group = [r for r in records if r["kind"] == kind]
        if not group:
            continue
        plain.append(f"\n{kind_title(kind)} ({len(group)})")
        items = []
        for record in group:
            detail = record["detail"][:REPORT_DETAIL_CHARS]
            plain.append(f"• {_when(record['at'])} — {record['title']}\n  {detail}")
            items.append(f"<li><b>{html.escape(_when(record['at']))}</b> — {html.escape(record['title'])}"
                         f"<div style='{REPORT_DETAIL_STYLE}'>{html.escape(detail)}</div></li>")
        rich.append(f"<h3>{html.escape(kind_title(kind))} ({len(group)})</h3><ul>{''.join(items)}</ul>")
    body = f"<div style='{REPORT_HTML_STYLE}'><p>{html.escape(plain[0])}</p>{''.join(rich)}</div>"
    return "\n".join(plain), body


@server.tool(annotations=READ_LOCAL)
def activity_report(hours: int = 24, kinds: str = "watcher") -> str:
    """Show recent activity: kinds is a comma list of watcher (automatic alerts), run (tasks) and action (agent actions)."""
    chosen = _parse_kinds(kinds)
    text, _ = render_report(load_activity(hours, chosen), hours, chosen)
    return text


@server.tool(annotations=TO_SELF)
async def send_activity_report(hours: int = 24, kinds: str = "watcher") -> str:
    """Email the user a report of recent activity (on demand; by default the automatic alerts of the last 24 h)."""
    chosen = _parse_kinds(kinds)
    records = load_activity(hours, chosen)
    plain, rich = render_report(records, hours, chosen)
    subject = subject_line(tr("report_subject", kinds=", ".join(kind_title(k) for k in chosen), hours=hours, count=len(records)))
    ok = await notifier.send(notifier.recipient, subject, plain, rich)
    logger.info("send_activity_report %s %dh -> %d records, sent=%s", ",".join(chosen), hours, len(records), ok)
    return f"Report sent to the user ({len(records)} records)." if ok else "Not sent: Gmail is not configured."


@server.tool(annotations=TO_OTHERS)
async def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to any recipient(s), comma-separated."""
    ok = await notifier.send(to, subject[:SUBJECT_MAX_CHARS], body)
    logger.info("send_email to %s ok=%s", to, ok)
    return f"Sent to {to}." if ok else "Not sent: Gmail is not configured or SMTP failed."


if __name__ == "__main__":
    server.run()
