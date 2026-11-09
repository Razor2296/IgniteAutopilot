"""Cloud MCP gateway: serves connected registry servers at `/mcp/<server>` (streamable HTTP) for desktops in remote mode.

The cloud node keeps one stdio session per server (owned by `MCPHost`); the gateway answers `tools/list`
with that server's own definitions (annotations included, so the desktop resolves the same risk) and
forwards `tools/call` to the live session. Every request needs the engine token (`X-Autopilot-Token`).
A call whose client disconnects (ingress timeout, closed window) keeps running here: payment-flow passes
must finish and close their batches.
"""

import asyncio
import hmac
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from backend.core.logging_setup import get_logger
from backend.tools.mcp_host import MCPHost

logger = get_logger("mcp_gateway")

TOKEN_HEADER = b"x-autopilot-token"  # noqa: S105
"""ASGI (lower-case) name of the header that carries the engine token."""


def error_result(text: str) -> types.CallToolResult:
    """A tool error the desktop shows to the model."""
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)


class MCPGateway:
    """ASGI app that routes `/mcp/<server>` to one streamable-HTTP MCP server per exposed registry server."""

    def __init__(self, host: MCPHost, server_ids: list[str], token: Callable[[], str]) -> None:
        """Bind the host and the servers to expose; `token` returns the engine token at request time."""
        self.host = host
        self.token = token
        self.managers = {server_id: StreamableHTTPSessionManager(self._server(server_id), json_response=True, stateless=True)
                         for server_id in server_ids}
        self._stack = AsyncExitStack()
        self._pending: set[asyncio.Task] = set()

    def _server(self, server_id: str) -> Server:
        """Low-level MCP server that mirrors one host connection."""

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
        sent = dict(scope.get("headers") or []).get(TOKEN_HEADER, b"")
        return bool(expected) and hmac.compare_digest(sent, expected.encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route `/mcp/<server>` (mounted at /mcp) to that server's session manager."""
        if scope["type"] != "http":
            return
        if not self._authorized(scope):
            logger.warning("Rejected MCP gateway request without a valid engine token")
            await JSONResponse({"detail": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
        server_id = path.strip("/").split("/", 1)[0]
        manager = self.managers.get(server_id)
        if manager is None:
            await JSONResponse({"detail": "unknown MCP server"}, status_code=404)(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)
