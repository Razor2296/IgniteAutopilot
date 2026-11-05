"""MCP host: connects every registry server (stdio or streamable HTTP) and routes tool calls.

All sessions are opened and closed in the same task (the server lifespan) because
the MCP transports use anyio cancel scopes. Tool calls may come from any task.
"""

import asyncio
import json
import os
import re
import sys
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams

from backend.core.logging_setup import data_dir, get_logger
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

TOOL_CALL_TIMEOUT_SECONDS = 300
"""Upper bound for one MCP tool call (a registry entry may raise it with `tool_timeout_seconds`)."""

MAX_TOOL_CALL_TIMEOUT_SECONDS = 1800
"""Ceiling for a per-server `tool_timeout_seconds`."""

CONNECT_TIMEOUT_SECONDS = 45
"""Upper bound for starting and initializing one MCP server."""

QUALIFIED_SEPARATOR = "__"
"""Separator between server id and tool name in Claude tool names."""

NO_OUTPUT = "(no output)"
"""Text returned for a tool call whose result has no content."""

_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_-]")


def qualify(server: str, tool: str) -> str:
    """Return the Claude-safe tool name `<server>__<tool>` (max 64 chars)."""
    return _SAFE_NAME.sub("_", f"{server}{QUALIFIED_SEPARATOR}{tool}")[:64]


def expand(value: str) -> str:
    """Expand `{python}`, `{app}`, `{data}` and `{secret:ENV_NAME}` placeholders."""
    value = value.replace("{python}", sys.executable).replace("{app}", str(APP_DIR)).replace("{data}", str(data_dir()))
    return re.sub(r"\{secret:([A-Z0-9_]+)\}", lambda m: get_secret(m.group(1)), value)


def tool_timeout(config: dict) -> int:
    """Seconds one tool call of a server may take: its `tool_timeout_seconds` (capped) or the default."""
    try:
        value = int(config.get("tool_timeout_seconds", TOOL_CALL_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        logger.warning("Invalid tool_timeout_seconds %r; using %ss", config.get("tool_timeout_seconds"), TOOL_CALL_TIMEOUT_SECONDS)
        return TOOL_CALL_TIMEOUT_SECONDS
    return max(1, min(value, MAX_TOOL_CALL_TIMEOUT_SECONDS))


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
        self.error = ""


class MCPHost:
    """Owns the MCP sessions and exposes their tools to the agent."""

    def __init__(self, registry: dict) -> None:
        """Keep the registry; call `start()` from the owning task."""
        self.registry = registry
        self.connections: dict[str, _Connection] = {}
        self._by_qualified: dict[str, tuple[_Connection, ToolInfo]] = {}

    async def start(self) -> None:
        """Connect every enabled server; failures are recorded, never fatal."""
        for server_id, config in self.registry.get("servers", {}).items():
            if not config.get("enabled", True):
                logger.info("MCP server %s disabled in registry", server_id)
                continue
            conn = _Connection(server_id, config)
            self.connections[server_id] = conn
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
            client = await conn.stack.enter_async_context(httpx2.AsyncClient(headers=headers, timeout=60))
            read, write = await conn.stack.enter_async_context(streamable_http_client(expand(cfg["url"]), http_client=client))
        else:
            raise ValueError(f"unknown transport {transport!r}")
        session = await conn.stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        conn.session = session
        conn.tools = await self._list_tools(conn)
        logger.info("MCP server %s connected (%s, %d tools)", conn.server_id, transport, len(conn.tools))

    async def _list_tools(self, conn: _Connection) -> list[ToolInfo]:
        """Page through `tools/list` and resolve each tool's risk."""
        overrides = conn.config.get("risk_overrides", {})
        tools: list[ToolInfo] = []
        page = await conn.session.list_tools()
        while True:
            for tool in page.tools:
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
        try:
            await conn.stack.aclose()
        except Exception as exc:  # shutdown of a broken transport may raise anything
            logger.warning("Error closing MCP server %s: %s", conn.server_id, exc)
        conn.session = None

    async def stop(self) -> None:
        """Close every session in reverse start order."""
        for conn in reversed(list(self.connections.values())):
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
        """Return every connected tool in Anthropic `tools` format."""
        return [
            {
                "name": tool.qualified_name,
                "description": f"[{tool.server} | risk:{tool.risk.value}] {tool.description}"[:1024],
                "input_schema": tool.input_schema,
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
        timeout = tool_timeout(conn.config)
        try:
            result = await asyncio.wait_for(conn.session.call_tool(tool.name, arguments), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error("Tool %s timed out after %ss", qualified_name, timeout)
            return f"Tool {qualified_name} timed out after {timeout}s", True
        except Exception as exc:  # MCP/transport errors are reported back to Claude
            logger.error("Tool %s failed: %s", qualified_name, exc)
            return f"Tool {qualified_name} failed: {type(exc).__name__}: {exc}", True
        text, is_error = result_to_text(result)
        logger.info("Tool %s finished (error=%s, %d chars)", qualified_name, is_error, len(text))
        return text, is_error

    def risk_of(self, qualified_name: str) -> Risk:
        """Return the risk of a tool (destructive when unknown)."""
        tool = self.tool(qualified_name)
        return tool.risk if tool else Risk.DESTRUCTIVE
