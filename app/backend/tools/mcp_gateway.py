"""Cloud MCP gateway: serves connected registry servers at `/mcp/<server>` (streamable HTTP) for desktops in remote mode.

The cloud node keeps one stdio session per server (owned by `MCPHost`); the gateway answers `tools/list`
with that server's own definitions (annotations included, so the desktop resolves the same risk) and
forwards `tools/call` to the live session. Every request needs the engine token (`X-Autopilot-Token`).
A call whose client disconnects (ingress timeout, closed window) keeps running here: payment-flow passes
must finish and close their batches.
"""

import asyncio
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from contextlib import AsyncExitStack
from contextvars import ContextVar
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from backend.core.i18n import current_language, tr, tr_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.schemas import MCPDecideTaskRequest, MCPStartTaskRequest, UploadRequest
from backend.core.settings import get_secret
from backend.tools.mcp_host import MCPHost

logger = get_logger("mcp_gateway")

TOKEN_HEADER = b"x-autopilot-token"  # noqa: S105
"""ASGI (lower-case) name of the header that carries the engine token."""

AUTHORIZATION_HEADER = module_value("mcp_gateway", "authorization_header").encode("ascii")
"""ASGI name for the optional Bearer alias of the engine token."""

OAUTH_PATH_MARKERS = tuple(module_value("mcp_gateway", "oauth_path_markers"))
"""Path fragments Cursor/other MCP clients probe for OAuth; Autopilot uses a static token header instead."""

OAUTH_NOT_SUPPORTED = module_value("mcp_gateway", "oauth_not_supported")
"""RFC 6749-shaped body so MCP clients that require a string `error` field stop the OAuth flow cleanly."""


OWNER_HEADER = module_value("mcp_gateway", "owner_header").encode("ascii")
"""Independent credential for a named approval owner."""

OWNER_TOOLS = frozenset(module_value("agent", "owner_decision_tools"))
"""Calls requiring an authenticated decision maker."""

approval_actor: ContextVar[str] = ContextVar("approval_actor", default="")


def approval_aliases() -> list[str]:
    """Return the configured approval aliases. The credential digests stay inside this function."""
    try:
        owners = json.loads(get_secret(module_value("mcp_gateway", "owner_secret")) or "{}")
    except ValueError:
        logger.warning("Invalid approval owner configuration")
        return []
    if not isinstance(owners, dict):
        return []
    return [name for name in owners if re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name)]


def provisioned_alias(name: str) -> str:
    """Return the configured approval alias matching name, or empty when it is not enrolled."""
    wanted = name.strip().lower()
    if not wanted:
        return ""
    matches = [alias for alias in approval_aliases() if alias.lower() == wanted]
    return matches[0] if len(matches) == 1 else ""


def owner_identity(headers: list, engine_token: str) -> str:
    """Resolve one credential to a configured pseudonymous owner. Never trust caller-supplied names."""
    tokens = [value for key, value in headers if key.lower() == OWNER_HEADER]
    if len(tokens) != 1 or not tokens[0] or hmac.compare_digest(tokens[0], engine_token.encode()):
        return ""
    try:
        owners = json.loads(get_secret(module_value("mcp_gateway", "owner_secret")) or "{}")
    except ValueError:
        logger.warning("Invalid approval owner configuration")
        return ""
    if not isinstance(owners, dict):
        return ""
    digest = hashlib.sha256(tokens[0]).hexdigest()
    matches = [name for name, expected in owners.items() if re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name)
               and isinstance(expected, str) and expected.isascii() and hmac.compare_digest(expected, digest)]
    return matches[0] if len(matches) == 1 else ""


def error_result(text: str) -> types.CallToolResult:
    """A tool error the desktop shows to the model."""
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)


def is_oauth_probe(path: str) -> bool:
    """True when the request is an OAuth discovery or token endpoint probe, not an MCP session call."""
    lower = path.lower()
    return any(marker in lower for marker in OAUTH_PATH_MARKERS)


class MCPGateway:
    """ASGI app that routes `/mcp/<server>` to one streamable-HTTP MCP server per exposed registry server."""

    def __init__(self, host: MCPHost, server_ids: list[str], token: Callable[[], str],
                 agent_handlers: dict[str, Callable[..., Any]] | None = None,
                 local_owner: Callable[[str], str] | None = None,
                 hosted_session_reviewer: bool = False) -> None:
        """Bind the host and the servers to expose; `token` returns the engine token at request time.

        `local_owner` may resolve an enrolled alias from this machine's saved credentials, including
        when a session owner header is already present. `hosted_session_reviewer` is the cloud proof
        of concept: one valid session owner token may record a vote as another provisioned alias
        named in `reviewer`. Loopback leaves that flag false and keeps the saved-credential path.
        """
        self.host = host
        self.token = token
        self.agent_handlers = agent_handlers or {}
        self.local_owner = local_owner
        self.hosted_session_reviewer = hosted_session_reviewer
        self.managers = {server_id: StreamableHTTPSessionManager(self._server(server_id), json_response=True, stateless=True)
                         for server_id in server_ids}
        self._stack = AsyncExitStack()
        self._pending: set[asyncio.Task] = set()

    def _server(self, server_id: str) -> Server:
        """Low-level MCP server that mirrors one host connection."""

        if server_id == "agent":
            return self._agent_server()

        async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
            """The connected server's own tool definitions."""
            return types.ListToolsResult(tools=self.host.server_tools(server_id))

        async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            """Forward the call; a client that disconnects does not cancel it."""
            arguments = dict(params.arguments or {})
            qualified = f"{server_id}__{params.name}"
            if qualified in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__process_payment_inbox"):
                arguments["initiator"] = approval_actor.get() or "mcp"
                if approval_actor.get() or params.name == "reconcile_payments":
                    arguments.pop("scheduled", None)
            if qualified in OWNER_TOOLS:
                if not approval_actor.get():
                    return error_result(tr("owner_required"))
                if server_id == "documents":
                    arguments["actor"] = approval_actor.get()
            task = asyncio.ensure_future(self.host.call_server_tool(server_id, params.name, arguments))
            self._pending.add(task)
            task.add_done_callback(self._finished)
            try:
                return await asyncio.shield(task)
            except KeyError:
                logger.warning("Gateway call to unknown tool %s/%s", server_id, params.name)
                return error_result(f"{server_id} has no connected tool {params.name}")
            except TimeoutError:
                logger.error("Gateway call %s/%s timed out", server_id, params.name)
                return error_result(f"{server_id}/{params.name} timed out on the cloud node")
            except Exception as exc:  # MCP/transport errors of the child become tool errors for the desktop
                logger.error("Gateway call %s/%s failed: %s", server_id, params.name, exc)
                return error_result(f"{server_id}/{params.name} failed on the cloud node: {type(exc).__name__}: {exc}")

        return Server(f"autopilot-cloud-{server_id}", on_list_tools=list_tools, on_call_tool=call_tool)

    def _agent_server(self) -> Server:
        """Create the first-party MCP surface for starting and supervising Autopilot runs."""

        async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
            """Describe the guarded agent run tools."""
            return types.ListToolsResult(tools=[
                types.Tool(
                    name="start_task",
                    description="Start a new task only. Never relay approval or rejection as a new task. "
                                "For a reconciliation decision use reconciliation_status then decide_task directly, "
                                "even in a new chat. If this connection lacks decide_task, use the authenticated "
                                "Ignite Autopilot cloud connection for the same saved proposal.",
                    inputSchema={**MCPStartTaskRequest.model_json_schema(), "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
                ),
                types.Tool(
                    name="upload_file",
                    description="Stage a user-authorized file in private Blob Storage. Pass the returned upload_id in start_task.",
                    inputSchema={**UploadRequest.model_json_schema(), "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
                ),
                types.Tool(
                    name="reconciliation_status",
                    description="Read saved results from Neon (no live agent session required). After a restart or from a new chat, "
                                "pass pending_only or a reconciliation_id, show the proposal, and use pending_decision with "
                                "decide_task only after the owner explicitly decides. For operational recommendations "
                                "select the exact case from pending_decisions and supply the owner's reason. "
                                "Never repeat the reconciliation.",
                    inputSchema={"type": "object", "properties": {
                        "reconciliation_id": {"type": "string", "format": "uuid"},
                        "language": {"type": "string", "enum": ["es", "en"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                        "pending_only": {"type": "boolean", "default": False,
                                         "description": "Only proposals or recommendations still awaiting an owner decision."},
                    }, "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                ),
                types.Tool(
                    name="list_tasks",
                    description="List live tasks. Set include_saved to find pending reconciliation proposals after a restart "
                                "or when the original agent session is gone (Neon-backed proposal_* run ids).",
                    inputSchema={"type": "object", "properties": {
                        "include_saved": {"type": "boolean", "default": False},
                    }, "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                ),
                types.Tool(
                    name="get_task",
                    description="Get a live run or saved proposal. If decision_redirect is present, check reconciliation_status "
                                "and submit the owner's explicit choice via decide_task on the verified pair. "
                                "Do not repeat the question or treat task completion as business approval.",
                    inputSchema={"type": "object", "properties": {
                        "run_id": {"type": "string", "description": "Live run id or proposal_<uuid> from list_tasks/include_saved."},
                        "after": {"type": "integer", "minimum": 0, "description": "Return events whose sequence is at or after this index."},
                    }, "required": ["run_id"], "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                ),
                types.Tool(
                    name="decide_task",
                    description="Record the owner's explicit approval or rejection for one tool call that is already waiting. "
                                "This is the same decision as the Approve button. Call it only after the user decides that exact call. "
                                "Denying a proposed release records a business rejection. For a saved pending_decision, true "
                                "records one vote, false rejects it. Check is_test first. A first approval leaves the draft "
                                "waiting for a different person at the same level. Never repeat a vote or reuse a stale call ID. "
                                "Only final confirmation releases a report. Review cases record advice only. "
                                "Optional reviewer selects which enrolled local credential to present (julian, razor, …). "
                                "On a hosted connection a valid session owner token may record the vote as that "
                                "provisioned alias. "
                                "Poll status for the final result before reporting success.",
                    inputSchema={**MCPDecideTaskRequest.model_json_schema(), "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
                ),

                types.Tool(
                    name="cancel_task",
                    description="Cancel a running Autopilot task and deny its pending approvals.",
                    inputSchema={"type": "object", "properties": {
                        "run_id": {"type": "string", "description": "Run id returned by start_task."},
                    }, "required": ["run_id"], "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
                ),
            ])

        async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            """Run one first-party tool callback and return a JSON text result."""
            handler = self.agent_handlers.get(params.name)
            if handler is None:
                return error_result(f"Autopilot agent has no tool {params.name}")
            arguments = dict(params.arguments or {})
            owner_token = None
            if params.name == "decide_task":
                reviewer = str(arguments.get("reviewer") or "").strip()
                actor = approval_actor.get()
                local = ""
                if self.local_owner is not None and (reviewer or not actor):
                    local = await asyncio.to_thread(self.local_owner, reviewer)
                if local:
                    if reviewer and local.lower() != reviewer.lower():
                        logger.info("Named reviewer could not be verified from a saved approval credential")
                        return error_result(tr("reviewer_unverified", reviewer=reviewer))
                    if actor and actor.lower() != local.lower():
                        logger.info("Named reviewer credential replaced the session owner header")
                    owner_token = approval_actor.set(local)
                    actor = local
                    logger.info("Resolved loopback MCP decision actor from a saved approval credential")
                elif reviewer and self.local_owner is not None and not actor:
                    logger.info("Named reviewer could not be verified from a saved approval credential")
                    return error_result(tr("reviewer_unverified", reviewer=reviewer))
                elif not actor:
                    return error_result(tr("owner_required"))
                elif reviewer and actor.lower() != reviewer.lower():
                    mapped = provisioned_alias(reviewer) if self.hosted_session_reviewer else ""
                    if not mapped:
                        logger.info("Named reviewer does not match the authenticated owner token")
                        return error_result(tr("reviewer_mismatch", reviewer=reviewer))
                    owner_token = approval_actor.set(mapped)
                    actor = mapped
                    logger.info("Mapped hosted decision reviewer to a provisioned approval alias")
            try:
                result = handler(arguments)
                if hasattr(result, "__await__"):
                    result = await result
                if params.name == "reconciliation_status" and not result["runs"]:
                    language = arguments.get("language") or current_language()
                    result = {"message": tr_language(language, "reconciliation_empty"), **result}
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))])
            except Exception as exc:
                if params.name == "decide_task":
                    logger.warning("Decision request failed (%s)", type(exc).__name__)
                    if isinstance(exc, PermissionError):
                        return error_result(tr("owner_required"))
                    return error_result(tr("reconciliation_unavailable" if isinstance(exc, RuntimeError) else "approval_expired"))
                logger.error("Autopilot agent MCP tool %s failed: %s", params.name, exc, exc_info=True)
                if params.name == "reconciliation_status":
                    return error_result(tr_language(arguments.get("language") or current_language(), "reconciliation_unavailable"))
                return error_result(f"Autopilot agent tool {params.name} failed: {type(exc).__name__}")
            finally:
                if owner_token is not None:
                    approval_actor.reset(owner_token)

        return Server("autopilot-agent", on_list_tools=list_tools, on_call_tool=call_tool)

    def _finished(self, task: asyncio.Task) -> None:
        """Forget a finished call and log a failure nobody awaited (its client had gone)."""
        self._pending.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Gateway call finished with an error: %s", task.exception())

    async def start(self) -> None:
        """Run every session manager (call from the lifespan task that will also call `stop`)."""
        for manager in self.managers.values():
            await self._stack.enter_async_context(manager.run())
        logger.info("MCP gateway serving %s", ", ".join(self.managers) or "nothing")

    async def stop(self) -> None:
        """Stop the session managers."""
        await self._stack.aclose()

    def _authorized(self, scope: Scope) -> bool:
        """True when the request carries the engine token (constant-time compare, fails closed)."""
        expected = self.token()
        headers = dict(scope.get("headers") or [])
        sent = headers.get(TOKEN_HEADER, b"")
        if not sent:
            auth = headers.get(AUTHORIZATION_HEADER, b"").decode("latin-1", errors="ignore")
            scheme, _, value = auth.partition(" ")
            if scheme.lower() == "bearer" and value:
                sent = value.strip().encode()
        return bool(expected) and bool(sent) and hmac.compare_digest(sent, expected.encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route `/mcp/<server>` (mounted at /mcp) to that server's session manager."""
        if scope["type"] != "http":
            return
        path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
        if is_oauth_probe(path):
            # Cursor probes OAuth on every remote HTTP MCP; answer with a valid OAuth error object (not FastAPI
            # `detail`) so the client abandons Sign In and continues with the configured token header.
            logger.info("Rejected OAuth probe on MCP gateway path %s", path)
            await JSONResponse(OAUTH_NOT_SUPPORTED, status_code=404)(scope, receive, send)
            return
        if not self._authorized(scope):
            logger.warning("Rejected MCP gateway request without a valid engine token")
            await JSONResponse({"detail": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        server_id = path.strip("/").split("/", 1)[0]
        manager = self.managers.get(server_id)
        if manager is None:
            await JSONResponse({"detail": "unknown MCP server"}, status_code=404)(scope, receive, send)
            return
        actor = await asyncio.to_thread(owner_identity, scope.get("headers", []), self.token())
        context = approval_actor.set(actor)
        try:
            await manager.handle_request(scope, receive, send)
        finally:
            approval_actor.reset(context)
