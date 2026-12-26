"""Local Autopilot engine: FastAPI on 127.0.0.1 with token auth (fail closed).

The desktop window talks to this process through its Python bridge; the engine
keeps running (watchers, notifications) when the window is closed.
"""

# Import required libraries
import asyncio
import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from starlette.requests import Request

from backend.core.activity import ActivityLog
from backend.core.attachments import AttachmentError, grant, save_upload
from backend.core.i18n import set_language, tr
from backend.core.logging_setup import configure_logging, get_logger
from backend.core.mcp_uploads import materialize_uploads, stage_upload
from backend.core.paths import data_dir
from backend.core.runs import RunStore, ThreadStore, is_safe_id, new_id
from backend.core.schemas import (
    ApprovalDecision,
    AttachRequest,
    LanguageRequest,
    MCPDecideTaskRequest,
    MCPStartTaskRequest,
    RunRequest,
    RunState,
    TranscribeRequest,
    UploadRequest,
)
from backend.core.settings import get_settings, load_mcp_registry
from backend.core.setup_check import SetupError, az_login, install_azure_cli
from backend.core.setup_check import check as setup_check
from backend.integrations.notifier import EmailNotifier
from backend.integrations.watchers import WatcherManager
from backend.processors.agent import AgentRunner
from backend.processors.brains import model_catalog
from backend.tools.mcp_gateway import OAUTH_NOT_SUPPORTED, OWNER_HEADER, MCPGateway, approval_actor, is_oauth_probe, owner_identity
from backend.tools.mcp_host import MCPHost
from backend.tools.memory import MemoryStore
from backend.voice.voice_processor import TranscriptionError, decode_audio, load_voice_note, save_voice_note, transcribe
from mcp_servers.shared.ide_client import personal_token, reviewer_credential

ENGINE_TOKEN_ENV = "AUTOPILOT_ENGINE_TOKEN"  # noqa: S105 — an env var name, not a token
"""Env var with the engine token on the cloud node (Key Vault AUTOPILOT-ENGINE-TOKEN); desktops use a token file."""

# Initialize logger
logger = get_logger("server")


TOKEN_FILE_NAME = "engine_token"  # noqa: S105
"""File in the data dir holding the shared secret between window and engine."""

TOKEN_HEADER = "X-Autopilot-Token"  # noqa: S105
"""Header that carries the engine token."""

ENGINE_VERSION = "0.2.0"
"""Engine version reported by /health."""

MIN_TOKEN_CHARS = 32
"""Shortest engine token accepted (file or AUTOPILOT_ENGINE_TOKEN)."""

# Function to return the path of the engine token file
def token_path() -> Path:
    """Return the path of the engine token file."""
    return data_dir() / TOKEN_FILE_NAME

# Function to return the engine token, creating a random 256-bit one on first start
def load_or_create_token() -> str:
    """Return the engine token: AUTOPILOT_ENGINE_TOKEN (cloud, from Key Vault) or a random 256-bit file token."""
    from_env = os.getenv(ENGINE_TOKEN_ENV, "").strip()
    if from_env:
        if len(from_env) < MIN_TOKEN_CHARS:
            raise RuntimeError(f"AUTOPILOT_ENGINE_TOKEN must have at least {MIN_TOKEN_CHARS} characters")
        return from_env
    path = token_path()
    try:
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if len(token) >= MIN_TOKEN_CHARS:
                return token
        token = secrets.token_urlsafe(32)
        path.write_text(token, encoding="utf-8")
        logger.info("New engine token created at %s", path)
        return token
    except OSError as exc:
        logger.error("Engine token unavailable: %s", exc)
        raise

# Class to represent the engine
class Engine:
    """Process-wide collaborators created in the lifespan."""

    host: MCPHost
    runs: RunStore
    threads: ThreadStore
    memory: MemoryStore
    activity: ActivityLog
    notifier: EmailNotifier
    runner: AgentRunner
    watchers: WatcherManager
    gateway: MCPGateway | None = None
    token: str = ""
    tasks: set = set()
    server: Any = None
    setup_job: dict = {"job": "", "error": ""}


engine = Engine()


# Async context manager to start MCP servers, memory, watchers; stop them in the same task on shutdown.
@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start MCP servers, memory, watchers; stop them in the same task on shutdown."""
    configure_logging()
    engine.token = load_or_create_token()
    engine.host = MCPHost(load_mcp_registry())
    await engine.host.start()
    engine.runs = RunStore()
    engine.threads = ThreadStore()
    engine.memory = MemoryStore()
    engine.notifier = EmailNotifier()
    engine.activity = ActivityLog(engine.memory, engine.notifier)
    engine.host.on_decision = engine.activity.record_decision
    engine.runner = AgentRunner(
        engine.host, engine.threads, engine.activity, engine.memory,
        owner_resolver=lambda reviewer="": desktop_owner(engine.token, reviewer),
    )
    engine.watchers = WatcherManager(engine.activity, engine.host)
    exposed = get_settings().expose_mcp_servers
    if exposed:
        agent_handlers = {
            "start_task": _mcp_start_task,
            "upload_file": _mcp_upload_file,
            "reconciliation_status": _mcp_reconciliation_status,
            "list_tasks": _mcp_list_tasks,
            "get_task": _mcp_get_task,
            "decide_task": _mcp_decide_task,
            "cancel_task": _mcp_cancel_task,
        }
        server_ids = [name for name in exposed if name == "agent" or name in engine.host.connections]
        def local_owner(reviewer: str = "") -> str:
            """Resolve a saved approval credential only on the loopback desktop engine."""
            if get_settings().host not in ("127.0.0.1", "localhost", "::1"):
                return ""
            return desktop_owner(engine.token, reviewer)

        engine.gateway = MCPGateway(
            engine.host, server_ids, lambda: engine.token,
            agent_handlers=agent_handlers if "agent" in server_ids else None,
            local_owner=local_owner,
            hosted_session_reviewer=get_settings().host not in ("127.0.0.1", "localhost", "::1"),
        )
        await engine.gateway.start()
    delivery_task = asyncio.create_task(engine.activity.deliver_decisions())
    memory_task = asyncio.create_task(engine.memory.ensure_schema())
    engine.watchers.start()
    logger.info("Autopilot engine %s ready", ENGINE_VERSION)
    try:
        yield
    finally:
        delivery_task.cancel()
        await asyncio.gather(delivery_task, return_exceptions=True)
        memory_task.cancel()
        await engine.watchers.stop()
        if engine.gateway is not None:
            await engine.gateway.stop()
            engine.gateway = None
        await engine.host.stop()
        logger.info("Autopilot engine stopped")


app = FastAPI(title="Ignite Autopilot engine", version=ENGINE_VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def reject_oauth_probes(request: Request, call_next: Callable) -> Any:
    """Cursor Customize probes OAuth on the host root (outside `/mcp`); return RFC-shaped JSON, not FastAPI `detail`."""
    if is_oauth_probe(request.url.path):
        logger.info("Rejected OAuth probe on engine path %s", request.url.path)
        return JSONResponse(OAUTH_NOT_SUPPORTED, status_code=404)
    return await call_next(request)


async def mcp_gateway(scope: dict, receive: Callable, send: Callable) -> None:
    """`/mcp/<server>`: the cloud MCP gateway (404 on engines that expose no server)."""
    if engine.gateway is None:
        if scope["type"] == "http":
            await JSONResponse({"detail": "not found"}, status_code=404)(scope, receive, send)
        return
    await engine.gateway(scope, receive, send)


app.mount("/mcp", mcp_gateway)

# Function to require the engine token
def require_token(x_autopilot_token: str = Header(default="")) -> None:
    """Reject requests without the engine token (constant-time compare)."""
    if not engine.token or not hmac.compare_digest(x_autopilot_token.encode(), engine.token.encode()):
        logger.warning("Rejected request with missing/invalid engine token")
        raise HTTPException(status_code=401, detail="unauthorized")

# Function to return a run or raise 404
def _run_or_404(run_id: str):
    """Return a run or raise 404."""
    run = engine.runs.get(run_id) if is_safe_id(run_id) else None
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run

# Endpoint to return the health of the engine
@app.get("/health")
async def health() -> dict:
    """Liveness probe (no auth, no data)."""
    return {"ok": True, "version": ENGINE_VERSION}

# Endpoint to return the status of the engine
@app.get("/api/status", dependencies=[Depends(require_token)])
async def status() -> dict:
    """Return servers, watchers, memory and notification state for the UI."""
    settings = get_settings()
    return {
        "version": ENGINE_VERSION,
        "model": settings.model,
        "models": model_catalog(),
        "profile": settings.profile.model_dump(),
        "servers": [server.model_dump() for server in engine.host.statuses()],
        "watchers": engine.watchers.status,
        "health": engine.watchers.health.latest,
        "memory_ready": engine.memory.ready,
        "email_configured": engine.notifier.configured(),
        "workspace_roots": settings.workspace_roots,
        "active_runs": [run.summary().model_dump(mode="json") for run in engine.runs.active()],
    }

# Endpoint to return the threads of the engine
@app.get("/api/threads", dependencies=[Depends(require_token)])
async def list_threads() -> list[dict]:
    """Return thread headers, newest first."""
    return engine.threads.list()

# Endpoint to return one thread's transcript
@app.get("/api/threads/{thread_id}", dependencies=[Depends(require_token)])
async def get_thread(thread_id: str) -> dict:
    """Return one thread's transcript (Claude messages stay server-side)."""
    if not is_safe_id(thread_id):
        raise HTTPException(status_code=400, detail="invalid thread id")
    thread = engine.threads.load(thread_id)
    return {key: thread.get(key) for key in ("id", "title", "project", "model", "transcript", "updated_at")}

# Endpoint to delete a thread
@app.delete("/api/threads/{thread_id}", dependencies=[Depends(require_token)])
async def delete_thread(thread_id: str) -> dict:
    """Delete a thread."""
    if not is_safe_id(thread_id):
        raise HTTPException(status_code=400, detail="invalid thread id")
    return {"deleted": engine.threads.delete(thread_id)}

# Endpoint to start a run
@app.post("/api/runs", dependencies=[Depends(require_token)])
async def start_run(request: RunRequest) -> dict:
    """Start an agent run in the background and return its ids."""
    thread_id = request.thread_id or new_id("thr")
    if not is_safe_id(thread_id):
        raise HTTPException(status_code=400, detail="invalid thread id")
    if any(run.thread_id == thread_id for run in engine.runs.active()):
        raise HTTPException(status_code=409, detail="this thread already has a running task")
    if request.model and request.model not in {item["id"] for item in model_catalog()}:
        raise HTTPException(status_code=422, detail=tr("model_unavailable", model=request.model))
    run = engine.runs.create(thread_id)
    task = asyncio.create_task(engine.runner.execute(run, request))
    engine.tasks.add(task)
    task.add_done_callback(engine.tasks.discard)
    return run.summary().model_dump(mode="json")


async def _mcp_start_task(arguments: dict[str, Any]) -> dict:
    """Start a user-requested agent run while keeping explicit approvals mandatory."""
    task = MCPStartTaskRequest.model_validate(arguments)
    attachments = await asyncio.to_thread(materialize_uploads, task.upload_ids) if task.upload_ids else []
    request = RunRequest(
        text=task.task.strip(), project=task.project, thread_id=task.thread_id, model=task.model,
        approve_for_me=False, attachments=attachments,
    )
    request._from_mcp = True
    request._initiator = approval_actor.get() or "mcp"
    return await start_run(request)


async def _mcp_upload_file(arguments: dict[str, Any]) -> dict:
    """Validate and stage one client-provided file without starting a task."""
    request = UploadRequest.model_validate(arguments)
    return await asyncio.to_thread(stage_upload, request.name, request.data_base64)


async def _mcp_reconciliation_status(arguments: dict[str, Any]) -> dict:
    """Read the shared Documents history through the existing MCP host.

    Raises:
        RuntimeError: The Documents connector could not read the history.
        ValueError: The connector returned malformed JSON.
    """
    text, is_error = await engine.host.call("documents__reconciliation_status", arguments)
    if is_error:
        raise RuntimeError("Reconciliation history could not be read.")
    return {"runs": json.loads(text)}


def _task_view(run) -> dict:
    """Return run metadata plus the call ids waiting for the same decision as the Approve button."""
    view = run.summary().model_dump(mode="json")
    view["pending_calls"] = [call_id for call_id, future in run.approvals.items() if not future.done()]
    for event in reversed(run.events):
        if event.data.get("decision_redirect"):
            view["next_tool"] = "reconciliation_status"
            view["decision_redirect"] = event.data["decision_redirect"]
            break
        if event.data.get("call_id") in view["pending_calls"] and event.data.get("proposal_release"):
            view["pending_decision"] = {"run_id": run.run_id, "call_id": event.data["call_id"]}
            view["reconciliation_id"] = event.data["arguments"].get("run_id")
            view["next_tool"] = "decide_task"
            break
    return view


def _proposal_view(row: dict) -> dict:
    """Describe a durable business decision without reconstructing an agent session."""
    if row.get("pending_decisions"):
        return {"run_id": f"review_{row['id']}", "reconciliation_id": str(row["id"]),
                "state": RunState.WAITING_APPROVAL.value, "pending_decisions": row["pending_decisions"],
                "pending_calls": [item["call_id"] for item in row["pending_decisions"]],
                "review_cases": row["review_cases"], "started_at": row["started_at"]}
    return {"run_id": f"proposal_{row['id']}", "reconciliation_id": str(row["id"]),
            "pending_decision": row.get("pending_decision"), "items": row.get("decision_items") or [],
            "first_approver": row.get("first_approver"), "approval_level": row.get("approval_level"),
            "is_test": row.get("is_test"), "process_hash": row.get("process_hash"),
            "batch_id": row.get("batch_id"), "process_start": row.get("process_start") or row["started_at"],
            "state": RunState.WAITING_APPROVAL.value if row.get("approval_call") else row["status"],
            "pending_calls": [row["approval_call"]] if row.get("approval_call") else [],
            "message": row["message"], "started_at": row["started_at"]}


async def _mcp_list_tasks(arguments: dict[str, Any]) -> list[dict]:
    """List live runs, optionally including staged proposals that survive restarts."""
    tasks = [_task_view(run) for run in engine.runs.active()]
    if arguments.get("include_saved") is True:
        history = await _mcp_reconciliation_status({"pending_only": True, "limit": 20})
        tasks.extend(_proposal_view(row) for row in history["runs"]
                     if row.get("pending_decision") or row.get("pending_decisions"))
    return tasks


async def _mcp_get_task(arguments: dict[str, Any]) -> dict:
    """Return one live run and its events from the requested sequence cursor."""
    reference = str(arguments.get("run_id") or "")
    if reference.startswith("review_"):
        history = await _mcp_reconciliation_status({"reconciliation_id": reference.removeprefix("review_")})
        if len(history["runs"]) != 1 or not history["runs"][0].get("pending_decisions"):
            raise ValueError("No pending recommendations")
        return {**_proposal_view(history["runs"][0]), "events": []}
    if reference.startswith("proposal_"):
        history = await _mcp_reconciliation_status({"reconciliation_id": reference.removeprefix("proposal_")})
        if len(history["runs"]) != 1 or not (history["runs"][0].get("is_test") or history["runs"][0].get("approval_call")
                                             or history["runs"][0].get("owner_decision")):
            raise ValueError("Unknown proposal")
        return {**_proposal_view(history["runs"][0]), "events": []}
    run = _run_or_404(reference)
    after = max(0, int(arguments.get("after", 0)))
    return {**_task_view(run), "events": [event.model_dump(mode="json") for event in run.events[after:]]}


def desktop_owner(engine_token: str, reviewer: str = "") -> str:
    """Resolve the signed-in owner, or a named reviewer whose saved credential matches that alias."""
    token = reviewer_credential(reviewer) if reviewer else personal_token()
    if not token:
        return ""
    alias = owner_identity([(OWNER_HEADER, token.encode())], engine_token)
    if reviewer and alias.lower() != reviewer.lower():
        logger.info("Requested reviewer does not match the saved approval credential")
        return ""
    return alias


async def _decide_saved_proposal(decision: MCPDecideTaskRequest, actor: str) -> dict:
    """Resolve only the persisted proposal returned by status, never replay an old agent tool."""
    reference = decision.run_id.partition("_")[2]
    history = await _mcp_reconciliation_status({"reconciliation_id": reference})
    rows = history["runs"]
    expected = {"run_id": decision.run_id, "call_id": decision.call_id}
    if decision.run_id.startswith("review_"):
        if (len(rows) != 1 or rows[0].get("is_test") or expected not in rows[0].get("pending_decisions", [])
                or not decision.reason.strip()):
            raise ValueError("Expected a pending recommendation and owner reason")
        _, error = await engine.host.call("documents__record_reconciliation_review", {
            "reconciliation_id": reference, "case_id": decision.call_id, "reason": decision.reason.strip(), "actor": actor,
            "decision": "approve" if decision.approved else "reject",
        })
        if error:
            raise RuntimeError("Recommendation could not be decided")
        return {**expected, "approved": decision.approved, "state": "done", "reconciliation_id": reference,
                "recommendation_only": True}
    if len(rows) != 1 or rows[0].get("pending_decision") != expected or str(rows[0]["id"]) != reference:
        raise ValueError("no pending proposal")
    if not decision.reason.strip():
        raise ValueError("A payment decision requires a reason")
    test = rows[0]["is_test"]
    tool = "documents__approve_reconciliation_test" if test else "documents__decide_reconciliation"
    result, error = await engine.host.call(tool, {
        "call_id": decision.call_id,
        "run_id": reference, "actor": actor, "decision": "approve" if decision.approved else "reject",
        "reason": decision.reason.strip(),
    })
    if error:
        raise RuntimeError("Saved proposal could not be decided")
    confirming = "AUTOPILOT_CONFIRMATION_REQUIRED=true" in result.splitlines()
    return {**expected, "approved": decision.approved, "decision_recorded": True,
            "state": RunState.WAITING_APPROVAL.value if confirming else ("done" if decision.approved else "failed"),
            "confirmation_required": confirming, "message": result.splitlines()[0], "reconciliation_id": reference}


async def _mcp_decide_task(arguments: dict[str, Any]) -> dict:
    """Record the owner's decision for one tool call that is already waiting.

    Raises:
        HTTPException: The run id is unknown.
        PermissionError: No owner is authenticated, or the named reviewer does not match that owner.
        ValueError: That call is not waiting for a decision.
    """
    actor = approval_actor.get()
    if not actor:
        raise PermissionError("An authenticated owner is required")
    decision = MCPDecideTaskRequest.model_validate(arguments)
    if decision.reviewer and decision.reviewer.lower() != actor.lower():
        raise PermissionError("Named reviewer does not match the authenticated owner")
    if decision.run_id.startswith(("proposal_", "review_")):
        return await _decide_saved_proposal(decision, actor)
    run = _run_or_404(decision.run_id)
    if not run.resolve_approval(decision.call_id, decision.approved, actor=actor, reason=decision.reason.strip()):
        raise ValueError("no pending approval for this call")
    logger.info("Run %s call %s %s through the MCP agent surface", run.run_id, decision.call_id,
                "approved" if decision.approved else "denied")
    return {"run_id": run.run_id, "call_id": decision.call_id, "approved": decision.approved,
            "state": RunState.RUNNING.value, "decision_recorded": True}


async def _mcp_cancel_task(arguments: dict[str, Any]) -> dict:
    """Cancel one live run and deny any approval that is still pending."""
    run = _run_or_404(str(arguments.get("run_id") or ""))
    if run.state not in (RunState.RUNNING, RunState.WAITING_APPROVAL):
        raise ValueError("task is already finished")
    run.cancel()
    logger.info("Run %s cancelled through the MCP agent surface", run.run_id)
    return {"run_id": run.run_id, "state": run.state.value, "cancelled": True}

# Endpoint to long-poll the events of a run from index `after`
@app.get("/api/runs/{run_id}/events", dependencies=[Depends(require_token)])
async def run_events(run_id: str, after: int = Query(default=0, ge=0)) -> dict:
    """Long-poll the events of a run from index `after`."""
    run = _run_or_404(run_id)
    events = await run.wait_events(after)
    return {"state": run.state.value, "events": [event.model_dump(mode="json") for event in events]}

@app.get("/api/reconciliations/pending", dependencies=[Depends(require_token)])
async def pending_reconciliations() -> dict:
    """List saved proposals for the desktop without starting a new task."""
    try:
        history = await _mcp_reconciliation_status({"pending_only": True, "limit": 20})
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=tr("reconciliation_unavailable")) from exc
    return {"proposals": [_proposal_view(row) for row in history["runs"] if row.get("pending_decision")]}


# Endpoint to approve or deny a pending tool call
@app.post("/api/runs/{run_id}/approvals/{call_id}", dependencies=[Depends(require_token)])
async def decide(run_id: str, call_id: str, decision: ApprovalDecision, request: Request) -> dict:
    """Approve or deny a pending tool call from the desktop or an authenticated hosted owner."""
    actor = "desktop"
    if engine.gateway is not None:
        actor = await asyncio.to_thread(owner_identity, request.headers.raw, engine.token)
        if not actor:
            raise HTTPException(status_code=403, detail=tr("owner_required"))
    saved_proposal = run_id.startswith("proposal_")
    run = None if saved_proposal else _run_or_404(run_id)
    payment_call = run and any(event.data.get("call_id") == call_id and event.data.get("name") in (
        "documents__decide_reconciliation", "documents__approve_reconciliation_test"
    ) for event in run.events)
    if engine.gateway is None and (saved_proposal or payment_call):
        actor = await asyncio.to_thread(desktop_owner, engine.token)
        if not actor:
            raise HTTPException(status_code=403, detail=tr("owner_required"))
    if saved_proposal:
        try:
            saved = MCPDecideTaskRequest(run_id=run_id, call_id=call_id, approved=decision.approved, reason=decision.reason)
            return {"ok": True, **await _decide_saved_proposal(saved, actor)}
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=tr(
                "approval_expired" if isinstance(exc, ValueError) else "reconciliation_unavailable")) from exc
    if not run or not run.resolve_approval(call_id, decision.approved, actor=actor, reason=decision.reason.strip()):
        raise HTTPException(status_code=409, detail="no pending approval for this call")
    logger.info("Run %s call %s %s by user", run_id, call_id, "approved" if decision.approved else "denied")
    return {"ok": True}

# Endpoint to cancel a run
@app.post("/api/runs/{run_id}/cancel", dependencies=[Depends(require_token)])
async def cancel(run_id: str) -> dict:
    """Cancel a run (pending approvals are denied)."""
    _run_or_404(run_id).cancel()
    return {"ok": True}

# Endpoint to transcribe a composer voice note (Gemini) and keep the audio for the history.
@app.post("/api/transcribe", dependencies=[Depends(require_token)])
async def transcribe_voice(request: TranscribeRequest) -> dict:
    """Transcribe a composer voice note (Gemini) and keep the audio for the history."""
    try:
        text = await transcribe(request.audio_base64, request.mime_type)
    except TranscriptionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    voice_id = save_voice_note(decode_audio(request.audio_base64, request.mime_type), request.mime_type) if text else ""
    return {"text": text, "voice_id": voice_id}


# Endpoint to return a stored voice note so a reopened chat can play it.
@app.get("/api/voice/{voice_id}", dependencies=[Depends(require_token)])
async def voice_note(voice_id: str) -> dict:
    """Return a stored voice note so a reopened chat can play it."""
    note = load_voice_note(voice_id)
    if note is None:
        raise HTTPException(status_code=404, detail="voice note not found")
    return {"audio_base64": note[0], "mime_type": note[1]}


# Endpoint to attach local files or folders (picked, dropped or pasted) and grant the MCP servers access.
@app.post("/api/attachments", dependencies=[Depends(require_token)])
async def attach(request: AttachRequest) -> dict:
    """Attach existing local files or folders and return their chip records."""
    try:
        return {"attachments": await asyncio.to_thread(grant, request.paths)}
    except AttachmentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Endpoint to store pasted or dropped bytes that have no disk path (screenshots, browser images).
@app.post("/api/uploads", dependencies=[Depends(require_token)])
async def upload(request: UploadRequest) -> dict:
    """Store pasted or dropped bytes under the uploads folder and return the chip record."""
    try:
        return {"attachment": await asyncio.to_thread(save_upload, request.name, request.data_base64)}
    except AttachmentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Endpoint to change the language (window, engine messages, agent replies, voice).
@app.post("/api/language", dependencies=[Depends(require_token)])
async def change_language(request: LanguageRequest) -> dict:
    """Persist the language in the user `.env` and return the updated profile."""
    try:
        set_language(request.language)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="language not saved") from exc
    return {"profile": get_settings().profile.model_dump()}


# Endpoint to diagnose the model keys on this PC (Azure CLI, sign-in, Key Vault).
@app.get("/api/setup", dependencies=[Depends(require_token)])
async def setup_status(full: bool = Query(default=False)) -> dict:
    """Return the first-run setup report plus the running setup job, if any."""
    report = await asyncio.to_thread(setup_check, full)
    return {**report, "job": engine.setup_job["job"], "job_error": engine.setup_job["error"]}


async def _run_setup_job(name: str, step: Callable[[], None]) -> None:
    """Run one blocking setup step in a thread and keep its outcome for the setup card."""
    engine.setup_job = {"job": name, "error": ""}
    try:
        await asyncio.to_thread(step)
    except SetupError as exc:
        logger.warning("Setup step %s failed: %s", name, exc)
        engine.setup_job["error"] = str(exc)
    finally:
        engine.setup_job["job"] = ""


def _start_setup_job(name: str, step: Callable[[], None]) -> dict:
    """Start a setup step in the background unless another one is running."""
    if engine.setup_job["job"]:
        raise HTTPException(status_code=409, detail=tr("setup_busy"))
    task = asyncio.create_task(_run_setup_job(name, step))
    engine.tasks.add(task)
    task.add_done_callback(engine.tasks.discard)
    return {"ok": True}


# Endpoint to sign in to Azure in the browser (first-run setup).
@app.post("/api/setup/login", dependencies=[Depends(require_token)])
async def setup_login() -> dict:
    """Start `az login` in the background; the browser opens for the sign-in."""
    return _start_setup_job("login", az_login)


# Endpoint to install the Azure CLI with winget (first-run setup).
@app.post("/api/setup/install-cli", dependencies=[Depends(require_token)])
async def setup_install_cli() -> dict:
    """Start the Azure CLI install in the background (Windows asks for elevation)."""
    return _start_setup_job("install", install_azure_cli)


# Endpoint to restart the engine so MCP servers and brains pick up the newly available keys.
@app.post("/api/setup/restart", dependencies=[Depends(require_token)])
async def setup_restart() -> dict:
    """Ask uvicorn to exit gracefully; the window starts a fresh engine."""
    if engine.server is None:
        raise HTTPException(status_code=409, detail=tr("restart_unavailable"))
    if engine.runs.active():
        raise HTTPException(status_code=409, detail=tr("restart_busy"))
    logger.info("Engine restart requested by the setup card")
    asyncio.get_running_loop().call_later(0.3, setattr, engine.server, "should_exit", True)
    return {"ok": True}


# Endpoint to return the newest activity records.
@app.get("/api/activity", dependencies=[Depends(require_token)])
async def activity(limit: int = Query(default=100, ge=1, le=200)) -> list[dict]:
    """Return the newest activity records."""
    return engine.activity.list(limit)


# Function to run the engine with uvicorn on the configured local address
def main() -> None:
    """Run the engine with uvicorn on the configured local address."""
    configure_logging()
    settings = get_settings()
    if settings.host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning("Engine bound to %s: it will be reachable from the network", settings.host)
    engine.server = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None))
    engine.server.run()


# Main function to run the engine
if __name__ == "__main__":
    """Main function to run the engine."""
    main()
