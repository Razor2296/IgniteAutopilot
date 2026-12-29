"""Payment-documents intake from Gmail: new messages with attachments, filtered before Ignite API sees them.

A message is rejected when it is spam (Gmail's spam folder is never read; spam headers or a failed
DMARC/SPF in Authentication-Results also reject), has no supported attachment, or does not refer to a
payment document (keywords in subject, body or file names). Each accepted attachment is then rejected
when it is corrupt (empty, unreadable PDF/image/Office file) or the antivirus finds a threat: Microsoft
Defender on Windows (MpCmdRun custom scan; a file that real-time protection removes right after it is
written counts as a virus too), ClamAV (`clamscan`) on the Linux cloud node. What survives is saved under
`<data>/payment_inbox/<date>/` for extraction.
"""

import email
import email.policy
import hashlib
import imaplib
import logging
import re
import shutil
import subprocess
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

try:
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient, ContentSettings
except ImportError:  # Local installs can keep using the existing disk-based path without Azure SDKs.
    DefaultAzureCredential = None
    BlobServiceClient = None
    ContentSettings = None

from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from backend.core.module_config import module_value
from backend.core.settings import SMTP_PASSWORD_ENV, get_secret, get_settings
from backend.processes.conciliacion_pagos.settings import payment_settings
from mcp_servers.shared.common import NO_WINDOW, server_data_dir

logger = logging.getLogger(__name__)

def mailbox() -> str:
    """Folder read for payment documents (AUTOPILOT_IMAP_MAILBOX; Gmail keeps spam in [Gmail]/Spam, which is never read)."""
    return get_settings().imap_mailbox


IMAP_TIMEOUT_SECONDS = module_value("payment_inbox", "imap_timeout_seconds", use_case="conciliacion_pagos")
"""Timeout of one IMAP session."""

MAX_MESSAGES_PER_RUN = module_value("payment_inbox", "max_messages_per_run", use_case="conciliacion_pagos")
"""Messages handled per run (keeps one run under the tool timeout)."""

MAX_ATTACHMENT_BYTES = module_value("payment_inbox", "max_attachment_bytes", use_case="conciliacion_pagos")
"""Largest attachment taken (Ignite API's own limit is lower for some types)."""

DEFENDER_TIMEOUT_SECONDS = module_value("payment_inbox", "defender_timeout_seconds", use_case="conciliacion_pagos")
"""Timeout of one Defender scan."""

DEFENDER_THREAT_EXIT = 2
"""MpCmdRun exit code when the scanned file contains a threat."""

DEFENDER_PATHS = tuple(module_value("payment_inbox", "defender_paths", use_case="conciliacion_pagos"))
"""Where Microsoft Defender's command-line scanner lives."""

CLAMSCAN_TIMEOUT_SECONDS = module_value("payment_inbox", "clamscan_timeout_seconds", use_case="conciliacion_pagos")
"""Timeout of one ClamAV scan (clamscan loads its signature database on every run)."""

CLAMSCAN_THREAT_EXIT = 1
"""clamscan exit code when the scanned file contains a threat (0 = clean, 2 = scan error)."""

ATTACHMENT_SUFFIXES = tuple(module_value("payment_inbox", "attachment_suffixes", use_case="conciliacion_pagos"))
"""Attachment types that can hold a payment document."""

IMAGE_SUFFIXES = tuple(module_value("payment_inbox", "image_suffixes", use_case="conciliacion_pagos"))
"""Attachments validated as images."""

OFFICE_SUFFIXES = tuple(module_value("payment_inbox", "office_suffixes", use_case="conciliacion_pagos"))
"""Attachments validated as Office (zip) packages."""

GENERATED_REPORT_PATTERN = re.compile(module_value("payment_inbox", "generated_report_pattern", use_case="conciliacion_pagos"), re.IGNORECASE)
"""Name format of Autopilot's automatically generated reconciliation workbooks."""

PAYMENT_KEYWORDS = tuple(module_value("payment_inbox", "payment_keywords", use_case="conciliacion_pagos"))
"""Words (accent-insensitive) that make a message or attachment refer to a payment document."""

SPAM_HEADERS = tuple(module_value("payment_inbox", "spam_headers", use_case="conciliacion_pagos"))
"""Headers that mark a message as spam."""

AUTH_FAILURES = re.compile(module_value("payment_inbox", "auth_failure_pattern", use_case="conciliacion_pagos"), re.IGNORECASE)
"""Authentication-Results verdicts that mark a message as spoofed."""


@dataclass
class Attachment:
    """One attachment of an accepted message."""

    name: str
    mime_type: str
    data: bytes
    path: Path | None = None
    sha256: str = ""
    reject_reason: str | None = None
    blob_name: str = ""
    blob_url: str = ""


@dataclass
class InboundMessage:
    """One message read from the mailbox, with its verdict."""

    uid: str
    message_id: str
    sender: str
    subject: str
    received_at: datetime | None
    body: str
    attachments: list[Attachment] = field(default_factory=list)
    reject_reason: str | None = None


def fold(text: str) -> str:
    """Lower-case text without accents (for keyword matching)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower()


def refers_to_payment(*texts: str) -> bool:
    """True when any text mentions a payment document."""
    folded = " ".join(fold(text).replace("_", " ").replace("-", " ") for text in texts)
    return any(keyword in folded for keyword in PAYMENT_KEYWORDS)


def is_spam(message: EmailMessage) -> bool:
    """True when spam headers are set or DMARC/SPF failed."""
    for header, flag in SPAM_HEADERS:
        if flag in str(message.get(header, "")).lower():
            return True
    return any(AUTH_FAILURES.search(str(value)) for value in message.get_all("Authentication-Results", []))


def plain_body(message: EmailMessage) -> str:
    """Text body of a message ('' when it has none)."""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        return str(part.get_content())[:20000]
    except (LookupError, ValueError) as exc:
        logger.warning("Body of %s not decoded: %s", message.get("Message-ID"), exc)
        return ""


def message_attachments(message: EmailMessage) -> list[Attachment]:
    """Supported attachments of a message (other files are ignored)."""
    found = []
    for part in message.iter_attachments():
        name = part.get_filename() or ""
        if not name.lower().endswith(ATTACHMENT_SUFFIXES) or GENERATED_REPORT_PATTERN.fullmatch(Path(name).name):
            continue
        data = part.get_payload(decode=True) or b""
        found.append(Attachment(name=Path(name).name, mime_type=part.get_content_type(), data=data[: MAX_ATTACHMENT_BYTES + 1]))
    return found


def parse_message(uid: str, raw: bytes) -> InboundMessage:
    """Parse an RFC 822 message and decide whether it is spam, lacks attachments or is not about payments."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    try:
        received = parsedate_to_datetime(str(message.get("Date"))) if message.get("Date") else None
    except (TypeError, ValueError) as exc:
        logger.debug("Message %s has an unreadable Date: %s", uid, exc)
        received = None
    message_id = str(message.get("Message-ID") or "").strip() or f"<uid-{uid}@{mailbox()}>"
    inbound = InboundMessage(
        uid=uid, message_id=message_id, sender=str(message.get("From", "")), subject=str(message.get("Subject", "")),
        received_at=received, body=plain_body(message), attachments=message_attachments(message),
    )
    settings = get_settings()
    sender = parseaddr(inbound.sender)[1].casefold()
    prefix = settings.email_subject_prefix.strip()
    if sender and sender == settings.smtp_user.casefold() and prefix and inbound.subject.startswith(prefix):
        inbound.reject_reason = "not_payment"
    elif is_spam(message):
        inbound.reject_reason = "spam"
    elif not inbound.attachments:
        inbound.reject_reason = "no_attachment"
    elif not refers_to_payment(inbound.subject, inbound.body[:4000], *(a.name for a in inbound.attachments)):
        inbound.reject_reason = "not_payment"
    return inbound


def is_corrupt(path: Path) -> bool:
    """True when a file is empty or cannot be opened as what its extension says."""
    suffix = path.suffix.lower()
    try:
        if path.stat().st_size == 0:
            return True
        if suffix == ".pdf":
            return len(PdfReader(str(path)).pages) == 0
        if suffix in IMAGE_SUFFIXES:
            with Image.open(path) as image:
                image.verify()
            return False
        if suffix in OFFICE_SUFFIXES:
            with zipfile.ZipFile(path) as package:
                return package.testzip() is not None or "[Content_Types].xml" not in package.namelist()
        path.read_bytes().decode("utf-8")
        return False
    except (OSError, PdfReadError, UnidentifiedImageError, zipfile.BadZipFile, UnicodeDecodeError, ValueError) as exc:
        logger.info("Corrupt attachment %s: %s", path.name, exc)
        return True


def defender_path() -> str:
    """Microsoft Defender's scanner ('' when not installed)."""
    return next((path for path in DEFENDER_PATHS if Path(path).is_file()), "")


def clamscan_path() -> str:
    """ClamAV's scanner on PATH ('' when not installed)."""
    return shutil.which("clamscan") or ""


def scan_with_clamav(path: Path, scanner: str) -> bool | None:
    """Scan a file with ClamAV: True = threat, False = clean, None = the scan failed."""
    try:
        proc = subprocess.run(
            [scanner, "--no-summary", "--infected", str(path)],
            capture_output=True, text=True, timeout=CLAMSCAN_TIMEOUT_SECONDS, check=False, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ClamAV scan of %s failed: %s", path.name, exc)
        return None
    if proc.returncode == CLAMSCAN_THREAT_EXIT:
        logger.warning("ClamAV found a threat in %s", path.name)
        return True
    if proc.returncode != 0:
        logger.warning("ClamAV could not scan %s (exit %d): %s", path.name, proc.returncode, proc.stderr.strip()[:200])
        return None
    return False


def scan_for_virus(path: Path) -> bool | None:
    """Scan a file with Defender (Windows) or ClamAV (Linux): True = threat, False = clean, None = no scanner worked."""
    if not path.exists():
        logger.warning("%s disappeared right after it was written (real-time protection)", path.name)
        return True
    scanner = defender_path()
    if not scanner:
        clamscan = clamscan_path()
        if clamscan:
            return scan_with_clamav(path, clamscan)
        logger.warning("No antivirus scanner on this node; %s was not scanned", path.name)
        return None
    try:
        proc = subprocess.run(
            [scanner, "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
            capture_output=True, text=True, timeout=DEFENDER_TIMEOUT_SECONDS, check=False, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Defender scan of %s failed: %s", path.name, exc)
        return None
    if proc.returncode == DEFENDER_THREAT_EXIT or not path.exists():
        logger.warning("Defender found a threat in %s", path.name)
        return True
    return False


def store_attachment(folder: Path, inbound: InboundMessage, attachment: Attachment) -> None:
    """Write an attachment to the intake folder and validate it (corrupt / virus); sets path, hash and reject reason."""
    attachment.sha256 = hashlib.sha256(attachment.data).hexdigest()
    if len(attachment.data) > MAX_ATTACHMENT_BYTES:
        attachment.reject_reason = "unsupported"
        return
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = Path(attachment.name.replace("\\", "/")).name or attachment.sha256
    target = folder / f"{inbound.uid}_{attachment.sha256[:8]}_{safe_name}"
    try:
        target.write_bytes(attachment.data)
    except OSError as exc:
        logger.warning("Attachment %s not written (%s); treating it as a threat", attachment.name, exc)
        attachment.reject_reason = "virus"
        return
    attachment.path = target
    if scan_for_virus(target):
        attachment.reject_reason = "virus"
        _discard(target)
    elif is_corrupt(target):
        attachment.reject_reason = "corrupt"
        _discard(target)


def _discard(path: Path) -> None:
    """Delete a rejected attachment (a missing file is fine)."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Rejected attachment %s not deleted: %s", path.name, exc)


def intake_folder() -> Path:
    """`<data>/payment_inbox/<date>/` for today's accepted attachments."""
    return server_data_dir() / "payment_inbox" / datetime.now(timezone.utc).strftime("%Y%m%d")


def upload_attachment(path: Path, attachment: Attachment, document_id: str) -> None:
    """Upload a clean attachment to Blob Storage with the metadata required by Event Grid processing."""
    settings = get_settings()
    if not payment_settings().blob_ingestion_enabled:
        return
    if DefaultAzureCredential is None or BlobServiceClient is None or ContentSettings is None:
        raise RuntimeError("Azure Blob Storage support is not installed in this runtime")
    if not settings.blob_account_url or not settings.blob_raw_container:
        raise RuntimeError("Blob ingestion is enabled but the storage account or raw container is not configured")
    attachment.blob_name = f"{attachment.sha256[:2]}/{attachment.sha256}"
    try:
        credential = DefaultAzureCredential()
        service = BlobServiceClient(account_url=settings.blob_account_url, credential=credential)
        try:
            blob = service.get_blob_client(settings.blob_raw_container, attachment.blob_name)
            blob.upload_blob(
                path.read_bytes(), overwrite=True,
                metadata={"document_id": document_id, "sha256": attachment.sha256},
                content_settings=ContentSettings(content_type=attachment.mime_type or "application/octet-stream"),
            )
            attachment.blob_url = blob.url
        finally:
            service.close()
            credential.close()
    except Exception as exc:
        logger.exception("Blob upload failed for document %s", document_id)
        raise RuntimeError(f"Blob upload failed for document {document_id}") from exc


def _imap() -> imaplib.IMAP4_SSL:
    """Open an authenticated IMAP session.

    Raises:
        RuntimeError: Gmail is not configured.
        imaplib.IMAP4.error, OSError: the session failed.
    """
    settings = get_settings()
    password = get_secret(SMTP_PASSWORD_ENV)
    if not (settings.smtp_user and password):
        raise RuntimeError("Gmail is not configured (AUTOPILOT_SMTP_USER and AUTOPILOT-SMTP-PASSWORD)")
    client = imaplib.IMAP4_SSL(settings.imap_host, timeout=IMAP_TIMEOUT_SECONDS)
    client.login(settings.smtp_user, password)
    return client


def fetch_new(state: dict[str, Any]) -> list[InboundMessage]:
    """Read messages newer than the last seen UID (the first run only records where the mailbox is).

    `state` holds `uidvalidity` and `last_uid` and is updated in place.

    Raises:
        RuntimeError: Gmail is not configured.
        imaplib.IMAP4.error, OSError: the mailbox could not be read.
    """
    client = _imap()
    try:
        client.select(mailbox(), readonly=True)
        validity = (client.response("UIDVALIDITY")[1] or [b""])[0]
        validity = validity.decode() if isinstance(validity, bytes) else str(validity or "")
        _, data = client.uid("search", None, "ALL")
        uids = [int(uid) for uid in (data[0] or b"").split()]
        if state.get("uidvalidity") != validity or "last_uid" not in state:
            state.update({"uidvalidity": validity, "last_uid": max(uids, default=0)})
            logger.info("Payment inbox baseline at UID %s", state["last_uid"])
            return []
        new = [uid for uid in uids if uid > int(state["last_uid"])][:MAX_MESSAGES_PER_RUN]
        messages = []
        for uid in new:
            _, parts = client.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((part[1] for part in parts if isinstance(part, tuple)), b"")
            messages.append(parse_message(str(uid), raw))
            state["last_uid"] = uid
        return messages
    finally:
        try:
            client.logout()
        except (imaplib.IMAP4.error, OSError) as exc:
            logger.debug("IMAP logout failed: %s", exc)
