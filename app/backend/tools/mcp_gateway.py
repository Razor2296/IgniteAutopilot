"""Cloud MCP gateway: serves connected registry servers at `/mcp/<server>` (streamable HTTP) for desktops in remote mode.

The cloud node keeps one stdio session per server (owned by `MCPHost`); the gateway answers `tools/list`
with that server's own definitions (annotations included, so the desktop resolves the same risk) and
forwards `tools/call` to the live session. Every request needs the engine token (`X-Autopilot-Token`).
A call whose client disconnects (ingress timeout, closed window) keeps running here: payment-flow passes
must finish and close their batches.
"""

import asyncio
import hmac
import json
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from backend.core.i18n import current_language, tr_language
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.schemas import MCPStartTaskRequest, UploadRequest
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
                 agent_handlers: dict[str, Callable[..., Any]] | None = None) -> None:
        """Bind the host and the servers to expose; `token` returns the engine token at request time."""
        self.host = host
        self.token = token
        self.agent_handlers = agent_handlers or {}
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
            task = asyncio.ensure_future(self.host.call_server_tool(server_id, params.name, dict(params.arguments or {})))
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
                    description="Start one user-requested Ignite Autopilot task. The agent's own approval policy remains enabled.",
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
                    description="Read a saved reconciliation or recent runs. Present each message to the user in their language.",
                    inputSchema={"type": "object", "properties": {
                        "reconciliation_id": {"type": "string", "format": "uuid"},
                        "language": {"type": "string", "enum": ["es", "en"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                    }, "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                ),
                types.Tool(
                    name="list_tasks",
                    description="List Autopilot tasks that are currently running or waiting for approval.",
                    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                ),
                types.Tool(
                    name="get_task",
                    description="Get an Autopilot task state and events after an optional event sequence cursor.",
                    inputSchema={"type": "object", "properties": {
                        "run_id": {"type": "string", "description": "Run id returned by start_task."},
                        "after": {"type": "integer", "minimum": 0, "description": "Return events whose sequence is at or after this index."},
                    }, "required": ["run_id"], "additionalProperties": False},
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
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
            try:
                result = handler(arguments)
                if hasattr(result, "__await__"):
                    result = await result
                if params.name == "reconciliation_status" and not result["runs"]:
                    language = arguments.get("language") or current_language()
                    result = {"message": tr_language(language, "reconciliation_empty"), **result}
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))])
            except Exception as exc:
                logger.error("Autopilot agent MCP tool %s failed: %s", params.name, exc, exc_info=True)
                if params.name == "reconciliation_status":
                    return error_result(tr_language(arguments.get("language") or current_language(), "reconciliation_unavailable"))
                return error_result(f"Autopilot agent tool {params.name} failed: {type(exc).__name__}")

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
        await manager.handle_request(scope, receive, send)
