"""MCP host: connects every registry server (stdio or streamable HTTP) and routes tool calls.

All sessions are opened and closed in the same task (the server lifespan) because
the MCP transports use anyio cancel scopes. Tool calls may come from any task.
"""

import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, PaginatedRequestParams, Tool

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.paths import data_dir
from backend.core.policy import resolve_risk
from backend.core.runtime import frozen_args
from backend.core.schemas import Risk, ServerStatus, ToolInfo
from backend.core.settings import APP_DIR, get_secret, get_settings

try:
    import httpx2  # bundled with mcp 2.x; only remote (HTTP) servers use it
except ImportError:
    httpx2 = None

logger = get_logger("mcp_host")

CHILD_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "USERNAME", "COMPUTERNAME", "ONEDRIVE",
)
"""Parent env vars a stdio MCP server inherits; secrets are only passed explicitly."""

TOOL_CALL_TIMEOUT_SECONDS = module_value("mcp_host", "tool_call_timeout_seconds")
"""Upper bound for one MCP tool call (a registry entry may raise it with `tool_timeout_seconds`, up to
`AUTOPILOT_MAX_TOOL_TIMEOUT_SECONDS`)."""

CONNECT_TIMEOUT_SECONDS = module_value("mcp_host", "connect_timeout_seconds")
"""Upper bound for starting and initializing one MCP server."""

QUALIFIED_SEPARATOR = "__"
"""Separator between server id and tool name in Claude tool names."""

NO_OUTPUT = "(no output)"
"""Text returned for a tool call whose result has no content."""

PLAIN_SUMMARY_ARG = "plain_summary"
"""Argument added to every tool that may wait for approval: the model's plain-language line for the approval card
(the agent strips it before the call reaches the MCP server)."""

PLAIN_SUMMARY_SCHEMA = module_value("mcp_host", "plain_summary_schema")
"""JSON schema of the plain-language summary argument."""

GATED_RISKS = (Risk.DESTRUCTIVE, Risk.EXTERNAL)
"""Risks whose tools may wait for the user's approval."""

_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_-]")


def qualify(server: str, tool: str) -> str:
    """Return the Claude-safe tool name `<server>__<tool>` (max 64 chars)."""
    return _SAFE_NAME.sub("_", f"{server}{QUALIFIED_SEPARATOR}{tool}")[:64]


REMOTE_CONNECT_TIMEOUT_SECONDS = module_value("mcp_host", "remote_connect_timeout_seconds")
"""Upper bound for connecting to a remote MCP server (a cloud node scaled to zero cold-starts in about a minute)."""

REMOTE_RETRY_SECONDS = module_value("mcp_host", "remote_retry_seconds")
"""Wait before trying again to connect a remote MCP server that did not answer."""

REMOTE_RECONNECT_RETRY_SECONDS = module_value("mcp_host", "remote_reconnect_retry_seconds")
"""Short retry delay after a live HTTP session fails, without polling an idle scale-to-zero service."""

HTTP_CONNECT_TIMEOUT_SECONDS = module_value("mcp_host", "http_connect_timeout_seconds")
"""Connect timeout of a remote (HTTP) MCP server; reads may last as long as the server's tool timeout."""


def expand(value: str) -> str:
    """Expand runtime paths, Key Vault secrets, and explicitly requested parent environment values."""
    value = value.replace("{python}", sys.executable).replace("{app}", str(APP_DIR)).replace("{data}", str(data_dir()))
    value = value.replace("{cloud}", get_settings().cloud_url)
    value = re.sub(r"\{secret:([A-Z0-9_]+)\}", lambda m: get_secret(m.group(1)), value)

    def parent_env(match: re.Match[str]) -> str:
        """Resolve an environment value explicitly named by this server's registry entry."""
        name = match.group(1)
        resolved = os.getenv(name)
        if resolved is None:
            logger.warning("Optional parent environment value %s is unavailable for this MCP server", name)
            return ""
        return resolved

    return re.sub(r"\{env:([A-Z0-9_]+)\}", parent_env, value)


def with_plain_summary(schema: dict[str, Any]) -> dict[str, Any]:
    """Copy of a tool's input schema that also requires `plain_summary` (unchanged when the tool already has that name)."""
    properties = dict(schema.get("properties") or {})
    if PLAIN_SUMMARY_ARG in properties:
        return schema
    properties[PLAIN_SUMMARY_ARG] = PLAIN_SUMMARY_SCHEMA
    return {**schema, "type": "object", "properties": properties, "required": [*(schema.get("required") or []), PLAIN_SUMMARY_ARG]}


def tool_allowed(config: dict, name: str) -> bool:
    """Registry filter of one server's tools: `tools` keeps only those names, `exclude_tools` drops names."""
    keep = config.get("tools")
    return (not keep or name in keep) and name not in (config.get("exclude_tools") or [])


def tool_timeout(config: dict) -> int:
    """Seconds one tool call of a server may take: its `tool_timeout_seconds` (capped by settings) or the default."""
    try:
        value = int(config.get("tool_timeout_seconds", TOOL_CALL_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        logger.warning("Invalid tool_timeout_seconds %r; using %ss", config.get("tool_timeout_seconds"), TOOL_CALL_TIMEOUT_SECONDS)
        return TOOL_CALL_TIMEOUT_SECONDS
    return max(1, min(value, get_settings().max_tool_timeout_seconds))


def build_child_env(extra: dict[str, str]) -> dict[str, str]:
    """Return the minimal env for a stdio server plus its explicit registry entries."""
    env = {key: os.environ[key] for key in CHILD_ENV_ALLOWLIST if key in os.environ}
    settings = get_settings()
    env.update({
        "PYTHONPATH": str(APP_DIR),
        "PYTHONIOENCODING": "utf-8",
        "AUTOPILOT_DATA_DIR": str(data_dir()),
        "AUTOPILOT_WORKSPACE_ROOTS": ";".join(settings.workspace_roots),
    })
    for key, value in extra.items():
        env[key] = expand(str(value))
    return env


def result_to_text(result: Any) -> tuple[str, bool]:
    """Flatten an MCP call result into (text, is_error)."""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            parts.append(block.text)
        elif kind == "image":
            parts.append(f"[image {getattr(block, 'mime_type', '')}]")
        elif kind == "resource":
            resource = getattr(block, "resource", None)
            parts.append(getattr(resource, "text", None) or f"[resource {getattr(resource, 'uri', '')}]")
        else:
            parts.append(f"[{kind or 'content'}]")
    structured = getattr(result, "structured_content", None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False, default=str))
    return "\n".join(parts) or NO_OUTPUT, bool(getattr(result, "is_error", False))


class _Connection:
    """One live MCP session with its tools."""

    def __init__(self, server_id: str, config: dict) -> None:
        """Store the registry entry; the session is opened by `MCPHost`."""
        self.server_id = server_id
        self.config = config
        self.stack = AsyncExitStack()
        self.session: ClientSession | None = None
        self.tools: list[ToolInfo] = []
        self.raw_tools: list[Tool] = []
        self.error = ""
        self.reconnect_requested = asyncio.Event()
        self.ready = asyncio.Event()


class MCPHost:
    """Owns the MCP sessions and exposes their tools to the agent."""

    def __init__(self, registry: dict) -> None:
        """Keep the registry; call `start()` from the owning task."""
        self.registry = registry
        self.connections: dict[str, _Connection] = {}
        self.on_decision: Callable[[str, dict], Awaitable[None]] | None = None
        self._by_qualified: dict[str, tuple[_Connection, ToolInfo]] = {}
        self._remote_tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        """Connect every enabled server; failures are recorded, never fatal.

        Remote (HTTP) servers connect in their own background task: the cloud node scales to zero and may take
        longer to wake up than a local server takes to start, and the engine must not wait for it."""
        for server_id, config in self.registry.get("servers", {}).items():
            if not config.get("enabled", True):
                logger.info("MCP server %s disabled in registry", server_id)
                continue
            conn = _Connection(server_id, config)
            self.connections[server_id] = conn
            if config.get("transport") == "http":
                self._remote_tasks.append(asyncio.create_task(self._hold_remote(conn), name=f"mcp-remote-{server_id}"))
                continue
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    await self._open(conn)
            except Exception as exc:  # any transport/server failure must not stop the others
                conn.error = f"{type(exc).__name__}: {exc}"[:300]
                logger.error("MCP server %s failed to start: %s", server_id, conn.error)
                await self._close(conn)
        self._reindex()

    async def _open(self, conn: _Connection) -> None:
        """Open the transport and session of one server and list its tools."""
        cfg = conn.config
        transport = cfg.get("transport", "stdio")
        if transport == "stdio":
            command = expand(cfg["command"])
            params = StdioServerParameters(
                command=command,
                args=frozen_args(command, [expand(str(arg)) for arg in cfg.get("args", [])]),
                env=build_child_env(cfg.get("env", {})),
                cwd=expand(cfg.get("cwd", "{app}")),
            )
            read, write = await conn.stack.enter_async_context(stdio_client(params))
        elif transport == "http":
            if httpx2 is None:
                raise RuntimeError("HTTP MCP servers need httpx2 (bundled with mcp 2.x)")
            headers = {key: expand(str(value)) for key, value in cfg.get("headers", {}).items()}
            timeout = httpx2.Timeout(tool_timeout(cfg) + HTTP_CONNECT_TIMEOUT_SECONDS, connect=HTTP_CONNECT_TIMEOUT_SECONDS)
            client = await conn.stack.enter_async_context(httpx2.AsyncClient(headers=headers, timeout=timeout))
            read, write = await conn.stack.enter_async_context(streamable_http_client(expand(cfg["url"]), http_client=client))
        else:
            raise ValueError(f"unknown transport {transport!r}")
        session = await conn.stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        conn.session = session
        conn.tools = await self._list_tools(conn)
        logger.info("MCP server %s connected (%s, %d tools)", conn.server_id, transport, len(conn.tools))

    async def _list_tools(self, conn: _Connection) -> list[ToolInfo]:
        """Page through `tools/list`, apply the registry's tool filter and resolve each tool's risk."""
        overrides = conn.config.get("risk_overrides", {})
        tools: list[ToolInfo] = []
        conn.raw_tools = []
        page = await conn.session.list_tools()
        while True:
            for tool in page.tools:
                if not tool_allowed(conn.config, tool.name):
                    continue
                conn.raw_tools.append(tool)
                tools.append(ToolInfo(
                    server=conn.server_id,
                    name=tool.name,
                    qualified_name=qualify(conn.server_id, tool.name),
                    description=(tool.description or "")[:1024],
                    input_schema=tool.input_schema or {"type": "object", "properties": {}},
                    risk=resolve_risk(tool.annotations, overrides.get(tool.name)),
                ))
            cursor = getattr(page, "next_cursor", None)
            if not cursor:
                return tools
            page = await conn.session.list_tools(params=PaginatedRequestParams(cursor=cursor))

    async def _close(self, conn: _Connection) -> None:
        """Close one server's session and transport, logging (not raising) errors."""
        conn.ready.clear()
        try:
            await conn.stack.aclose()
        except Exception as exc:  # shutdown of a broken transport may raise anything
            logger.warning("Error closing MCP server %s: %s", conn.server_id, exc)
        conn.session = None

    async def _hold_remote(self, conn: _Connection) -> None:
        """Own one remote server's session in this task (anyio scopes must close where they opened): connect,
        retrying while the cloud node wakes up, and keep the session until `stop()`."""
        reconnecting = False
        while not self._stopping.is_set():
            conn.stack = AsyncExitStack()
            try:
                async with asyncio.timeout(REMOTE_CONNECT_TIMEOUT_SECONDS):
                    await self._open(conn)
            except Exception as exc:  # a sleeping or unreachable cloud node must not stop the engine
                conn.error = f"{type(exc).__name__}: {exc}"[:300]
                await self._close(conn)
                retry_seconds = REMOTE_RECONNECT_RETRY_SECONDS if reconnecting else REMOTE_RETRY_SECONDS
                reconnecting = False
                logger.warning("Remote MCP server %s not connected (retry in %ss): %s", conn.server_id, retry_seconds, conn.error)
                try:
                    async with asyncio.timeout(retry_seconds):
                        await self._stopping.wait()
                except TimeoutError:
                    logger.debug("Retrying remote MCP server %s", conn.server_id)
                continue
            conn.error = ""
            conn.ready.set()
            self._reindex()
            await conn.reconnect_requested.wait()
            conn.reconnect_requested.clear()
            await self._close(conn)
            self._reindex()
            if self._stopping.is_set():
                return
            reconnecting = True

    async def stop(self) -> None:
        """Close remote sessions in their own tasks, then every local session in reverse start order."""
        self._stopping.set()
        for conn in self.connections.values():
            if conn.config.get("transport") == "http":
                conn.reconnect_requested.set()
        if self._remote_tasks:
            await asyncio.gather(*self._remote_tasks, return_exceptions=True)
        for conn in reversed(list(self.connections.values())):
            if conn.config.get("transport") != "http":
                await self._close(conn)
        self._by_qualified.clear()
        logger.info("MCP host stopped")

    def _reindex(self) -> None:
        """Rebuild the qualified-name lookup table."""
        self._by_qualified = {
            tool.qualified_name: (conn, tool)
            for conn in self.connections.values() if conn.session
            for tool in conn.tools
        }

    def statuses(self) -> list[ServerStatus]:
        """Return the state of every configured server for the UI."""
        return [
            ServerStatus(
                id=conn.server_id,
                title=conn.config.get("title", conn.server_id),
                transport=conn.config.get("transport", "stdio"),
                connected=conn.session is not None,
                error=conn.error,
                tools=conn.tools,
            )
            for conn in self.connections.values()
        ]

    def tool(self, qualified_name: str) -> ToolInfo | None:
        """Return the tool registered under a Claude tool name."""
        entry = self._by_qualified.get(qualified_name)
        return entry[1] if entry else None

    def claude_tools(self) -> list[dict[str, Any]]:
        """Return every connected tool in Anthropic `tools` format (approval-gated tools also ask for `plain_summary`)."""
        return [
            {
                "name": tool.qualified_name,
                "description": f"[{tool.server} | risk:{tool.risk.value}] {tool.description}"[:1024],
                "input_schema": with_plain_summary(tool.input_schema) if tool.risk in GATED_RISKS else tool.input_schema,
            }
            for _, tool in self._by_qualified.values()
        ]

    async def call(self, qualified_name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Run one tool call and return (text, is_error); errors become tool errors."""
        entry = self._by_qualified.get(qualified_name)
        if entry is None:
            logger.warning("Unknown tool requested: %s", qualified_name)
            return f"Unknown tool {qualified_name}", True
        conn, tool = entry
        session = conn.session
        timeout = tool_timeout(conn.config)
        try:
            async with asyncio.timeout(timeout):
                for attempt in range(2):
                    try:
                        result = await session.call_tool(tool.name, arguments)
                        break
                    except TimeoutError:
                        if conn.config.get("transport") == "http" and conn.session is session:
                            conn.ready.clear()
                            conn.reconnect_requested.set()
                        raise
                    except Exception as exc:  # a failed HTTP session must be reopened by its owner task
                        if conn.config.get("transport") != "http":
                            logger.error("Tool %s failed: %s", qualified_name, exc)
                            return f"Tool {qualified_name} failed: {type(exc).__name__}: {exc}", True
                        retry_tools = conn.config.get("retry_tools") or []
                        retry_safe = tool.name in retry_tools
                        logger.warning("Remote MCP call %s lost its session; reconnect requested", qualified_name)
                        if conn.session is session:
                            conn.ready.clear()
                            conn.reconnect_requested.set()
                        if not retry_safe or attempt:
                            return f"Tool {qualified_name} failed: {type(exc).__name__}: {exc}", True
                        if conn.session is session:
                            try:
                                async with asyncio.timeout(REMOTE_CONNECT_TIMEOUT_SECONDS + REMOTE_RECONNECT_RETRY_SECONDS):
                                    await conn.ready.wait()
                            except TimeoutError:
                                logger.error("Remote MCP reconnect timed out for %s", qualified_name)
                                return f"Tool {qualified_name} failed: remote MCP reconnect timed out", True
                        if conn.session is None:
                            return f"Tool {qualified_name} failed: remote MCP did not reconnect", True
                        session = conn.session
        except TimeoutError:
            logger.error("Tool %s timed out after %ss", qualified_name, timeout)
            return f"Tool {qualified_name} timed out after {timeout}s", True
        except Exception as exc:  # MCP/transport errors are reported back to Claude
            logger.error("Tool %s failed: %s", qualified_name, exc)
            return f"Tool {qualified_name} failed: {type(exc).__name__}: {exc}", True
        await self._dispatch_decision(conn, qualified_name, result)
        text, is_error = result_to_text(result)
        logger.info("Tool %s finished (error=%s, %d chars)", qualified_name, is_error, len(text))
        return text, is_error

    def server_tools(self, server_id: str) -> list[Tool]:
        """MCP tool definitions (annotations included) of one connected server, for the cloud gateway."""
        conn = self.connections.get(server_id)
        return list(conn.raw_tools) if conn and conn.session else []

    async def call_server_tool(self, server_id: str, name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Run one tool of a server and return the raw MCP result (the cloud gateway forwards it as is).

        Raises:
            KeyError: the server is not connected or does not expose the tool.
            TimeoutError: the call outlived the server's tool timeout.
        """
        conn = self.connections.get(server_id)
        if conn is None or conn.session is None or not any(tool.name == name for tool in conn.raw_tools):
            raise KeyError(f"{server_id}/{name}")
        async with asyncio.timeout(tool_timeout(conn.config)):
            result = await conn.session.call_tool(name, arguments)
        await self._dispatch_decision(conn, qualify(server_id, name), result)
        return result

    async def _dispatch_decision(self, conn: _Connection, tool: str, result: CallToolResult) -> None:
        """Consume the local Documents event once, before forwarding the result to other hosts."""
        if tool == "payments__process_payment_inbox":
            tool = "documents__process_payment_inbox"
        if (conn.config.get("transport") == "http" or result.is_error
                or not tool.startswith("documents__") or not result.content):
            return
        block = result.content[-1]
        body, marker, payload = getattr(block, "text", "").rpartition("\nAUTOPILOT_DECISION_EVENT=")
        if not marker or "\n" in payload:
            return
        try:
            block.text = body
            if result.structured_content and "result" in result.structured_content:
                result.structured_content["result"] = body
            event = json.loads(payload)
            if event.get("publish_id") and event.get("state") == "approved" and tool in (
                    "documents__decide_reconciliation", "documents__approve_reconciliation_test"):
                mirror = ("mirror__publish_reconciliation_mirrors" if event.get("operational")
                          else "mirror__retry_reconciliation_test_mirror")
                if self.tool(mirror):
                    try:
                        reply, failed = await self.call(mirror, {"run_id": event["publish_id"], "language": event["language"]})
                        event["mirrored"] = not failed and "AUTOPILOT_AZURE_MIRROR=confirmed" in reply.splitlines()
                    except Exception as exc:
                        logger.warning("Dashboard refresh deferred (%s)", type(exc).__name__)
            copy = event.pop("mirror_copy", None)
            if event.get("mirrored") and copy:
                body = body.replace(copy[0], copy[1], 1).replace(
                    "AUTOPILOT_AZURE_MIRROR=pending", "AUTOPILOT_AZURE_MIRROR=confirmed")
                block.text = body
                if result.structured_content and "result" in result.structured_content:
                    result.structured_content["result"] = body
            if self.on_decision:
                await self.on_decision(tool, event)
        except Exception as exc:
            logger.warning("Decision notification unavailable (%s)", type(exc).__name__)

    def risk_of(self, qualified_name: str) -> Risk:
        """Return the risk of a tool (destructive when unknown)."""
        tool = self.tool(qualified_name)
        return tool.risk if tool else Risk.DESTRUCTIVE
