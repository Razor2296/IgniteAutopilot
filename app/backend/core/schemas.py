"""Pydantic V2 contracts shared by the engine, the HTTP server and the desktop bridge."""

import hashlib
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value

logger = get_logger("schemas")


def process_reference(run_id: str) -> str:
    """Return the same public reference for status, approval cards and email."""
    return hashlib.sha256(run_id.encode()).hexdigest()[:12]


def utc_now() -> datetime:
    """Return the current UTC time (timezone-aware)."""
    return datetime.now(timezone.utc)


class Risk(str, Enum):
    """How dangerous a tool call is; drives the approval policy."""

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    EXTERNAL = "external"


class ToolInfo(BaseModel):
    """One MCP tool as exposed to Claude and the UI."""

    server: str = Field(description="MCP server id from the registry.")
    name: str = Field(description="Tool name inside its server.")
    qualified_name: str = Field(description="Claude-safe name: `<server>__<tool>`.")
    description: str = Field(default="", description="Tool description shown to Claude.")
    input_schema: dict[str, Any] = Field(default_factory=dict, description="JSON schema of the arguments.")
    risk: Risk = Field(description="Risk level resolved from annotations and registry overrides.")


class ServerStatus(BaseModel):
    """Connection state of one MCP server."""

    id: str = Field(description="Server id from the registry.")
    title: str = Field(default="", description="Human label for the UI.")
    transport: str = Field(description="`stdio` or `http`.")
    connected: bool = Field(description="True when the session is initialized.")
    error: str = Field(default="", description="Last connection error, user-safe.")
    tools: list[ToolInfo] = Field(default_factory=list, description="Tools the server exposes.")


class Attachment(BaseModel):
    """A file or folder attached in the composer (already granted to the MCP servers)."""

    path: str = Field(min_length=1, max_length=1024, description="Absolute local path.")
    name: str = Field(default="", max_length=260, description="File or folder name shown on the chip.")
    kind: Literal["file", "folder"] = Field(default="file", description="Whether the path is a file or a folder.")
    size: int = Field(default=0, ge=0, description="File size in bytes (0 for folders).")


class AttachRequest(BaseModel):
    """Paths picked, dropped or pasted in the composer."""

    paths: list[str] = Field(min_length=1, max_length=50, description="Existing local files or folders to attach.")


class UploadRequest(BaseModel):
    """Bytes pasted or dropped without a disk path (screenshots, images from a browser)."""

    name: str = Field(min_length=1, max_length=260, description="Original file name.")
    data_base64: str = Field(min_length=1, max_length=36_000_000, description="Base64 bytes (a data: URL prefix is accepted).")


class MCPStartTaskRequest(BaseModel):
    """An agent task submitted by an authenticated MCP client."""

    task: str = Field(min_length=1, max_length=20000, description="The user's task instruction.")
    project: str = Field(default="", description="Optional workspace project name.")
    thread_id: str = Field(default="", description="Optional existing thread ID.")
    model: str = Field(default="", max_length=80, description="Optional configured provider and model ID.")
    upload_ids: list[str] = Field(default_factory=list, max_length=50, description="IDs returned by upload_file for files to attach.")


class MCPDecideTaskRequest(BaseModel):
    """The owner's explicit decision for one tool call that is already waiting."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str = Field(min_length=1, max_length=64, description="Live run or saved proposal reference.")
    call_id: str = Field(min_length=1, max_length=80, description="Call id from the pending approval.")
    approved: bool = Field(description="True to run the waiting tool, False to deny it.")
    reason: str = Field(default="", max_length=module_value("foundry_reconciliation", "max_decision_reason_chars"),
                        description="Owner's reason for the decision, if supplied.")
    reviewer: str = Field(
        default="",
        max_length=48,
        pattern=r"^$|^[a-zA-Z0-9_-]{1,48}$",
        description="Optional enrolled alias so the local MCP client selects that person's saved credential. "
                    "On a hosted connection the owner token digest must belong to this alias. "
                    "Identity still comes only from the verified owner token digest, never from this name alone.",
    )


class LanguageRequest(BaseModel):
    """The language picked in Personalizar."""

    language: Literal["en", "es"] = Field(description="UI, engine messages and agent replies language (ISO 639-1).")


class RunRequest(BaseModel):
    """A user instruction that starts an agent run."""

    _initiator = PrivateAttr(default="desktop")
    """Trusted task origin for run audit only."""

    _from_mcp = PrivateAttr(default=False)
    """Internal transport origin set by the MCP handler, excluded from the public request schema."""

    thread_id: str = Field(default="", description="Conversation id; empty starts a new thread.")
    text: str = Field(min_length=1, max_length=20000, description="What the user asks Autopilot to do.")
    project: str = Field(default="", description="Optional workspace folder the run focuses on.")
    approve_for_me: bool = Field(default=False, description="Auto-approve destructive and external actions.")
    voice: bool = Field(default=False, description="True when `text` is the transcript of a voice note.")
    voice_id: str = Field(default="", pattern=r"^(vn_[0-9a-f]{20})?$", description="Stored voice note replayed in the history.")
    voice_seconds: float = Field(default=0, ge=0, le=3600, description="Duration of the voice note.")
    model: str = Field(default="", max_length=80, description="`provider:model` chosen in the picker; empty uses the default.")
    attachments: list[Attachment] = Field(default_factory=list, max_length=50, description="Files and folders attached to this message.")


class TranscribeRequest(BaseModel):
    """A voice note recorded in the composer."""

    audio_base64: str = Field(min_length=1, max_length=21_000_000, description="Base64 audio bytes.")
    mime_type: str = Field(default="audio/webm", max_length=80, description="MIME type reported by MediaRecorder.")


class ApprovalDecision(BaseModel):
    """The user's answer to a pending approval."""

    reason: str = Field(default="", max_length=module_value("foundry_reconciliation", "max_decision_reason_chars"),
                        description="Reason for a payment decision.")
    approved: bool = Field(strict=True, description="True to run the tool call, False to deny it.")


class EventType(str, Enum):
    """Kinds of events a run emits to the UI."""

    STATUS = "status"
    ASSISTANT_TEXT = "assistant_text"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_RESOLVED = "approval_resolved"
    DONE = "done"
    ERROR = "error"


class RunEvent(BaseModel):
    """One ordered event of a run (polled by the desktop)."""

    seq: int = Field(description="Monotonic index inside the run.")
    type: EventType = Field(description="Event kind.")
    at: datetime = Field(default_factory=utc_now, description="When the event happened (UTC).")
    data: dict[str, Any] = Field(default_factory=dict, description="Event payload.")


class RunState(str, Enum):
    """Lifecycle of a run."""

    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunSummary(BaseModel):
    """Run metadata returned when a run starts or is listed."""

    run_id: str = Field(description="Run id.")
    thread_id: str = Field(description="Conversation id the run belongs to.")
    state: RunState = Field(description="Current lifecycle state.")
    started_at: datetime = Field(default_factory=utc_now, description="Start time (UTC).")


class RunNotification(BaseModel):
    """Task summary formatted for the owner notification."""

    state: RunState = Field(description="Final execution state.")
    report_sha256: str = Field(default="", description="Checksum of the approved workbook for delayed delivery.")
    process_hash: str = Field(default="", description="Short hash shared by all decisions for this reconciliation.")
    process_start: datetime | None = Field(default=None, description="Original reconciliation start time.")
    decision_status: Literal["pending", "confirming", "approved", "rejected"] | None = Field(
        default=None, description="Persisted owner decision state for reconciliation notifications.")
    advisory: bool = Field(default=False, description="The decision concerns a recommendation only.")
    operational: bool = Field(default=False, description="True for a live proposal.")
    items: list[dict[str, Any]] = Field(default_factory=list, description="Business outcomes for the decision email.")
    language: Literal["en", "es"] | None = Field(default=None, description="Language of the generated report, if explicit.")
    module: str = Field(
        default="",
        description="Email module id from notifier.email_modules (`general` or `reconciliation`); empty uses payload heuristics.",
    )
    task: str = Field(default="", description="Short task title suitable for the email subject.")
    request: str = Field(default="", description="Brief readable excerpt of the user's request.")
    answer: str = Field(description="Final user-facing response.")
    summary: str = Field(default="", description="One-line executive summary taken from the main tool output.")
    metrics: dict[str, int] = Field(default_factory=dict, description="Numeric counts parsed from the reconciliation summary line.")
    azure_mirror: str = Field(default="", description="Azure SQL publication status reported by reconciliation.")
    pending_steps: list[str] = Field(default_factory=list, description="Unconfirmed steps after the reconciliation report was generated.")
    review_notice: str = Field(default="", description="Owner review request grounded in the reconciliation outcome.")
    documents: list[str] = Field(default_factory=list, description="Per-document result lines from the reconciliation output.")
    batch_id: str = Field(default="", description="Reconciliation batch / lote identifier when known.")
    actions: int = Field(description="Number of tool actions.")
    failed_actions: int = Field(description="Number of failed or denied tool actions.")
    files: list[str] = Field(default_factory=list, description="Local report files to attach to the notification email.")


class ActivityRecord(BaseModel):
    """One entry of the activity log (also the body of the notification email)."""

    kind: str = Field(description="`run`, `watcher` or `system`.")
    title: str = Field(description="One-line summary.")
    detail: str = Field(default="", description="Longer text: tools used, outcome, file info.")
    at: datetime = Field(default_factory=utc_now, description="When it happened (UTC).")
    meta: dict[str, Any] = Field(default_factory=dict, description="Structured extras (run id, file name, ...).")
    run_notification: RunNotification | None = Field(default=None, exclude=True, description="Transient data for the task email.")
