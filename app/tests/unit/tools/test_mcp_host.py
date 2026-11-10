"""MCP host helpers: tool name qualification, result flattening and child env isolation."""

import asyncio
import logging
from types import SimpleNamespace

from backend.core.schemas import Risk, ToolInfo
from backend.core.settings import get_settings
from backend.tools import mcp_host
from backend.tools.mcp_host import TOOL_CALL_TIMEOUT_SECONDS, build_child_env, expand, qualify, result_to_text, tool_allowed, tool_timeout

logger = logging.getLogger(__name__)


def test_registry_tool_filters_split_one_server_between_nodes():
    """`tools` keeps only the listed names (the cloud half), `exclude_tools` drops names (the local half)."""
    assert tool_allowed({}, "flow_status")
    assert tool_allowed({"tools": ["process_payment_inbox"]}, "process_payment_inbox")
    assert not tool_allowed({"tools": ["process_payment_inbox"]}, "flow_status")
    assert not tool_allowed({"exclude_tools": ["process_payment_inbox"]}, "process_payment_inbox")
    assert tool_allowed({"exclude_tools": ["process_payment_inbox"]}, "reconcile_pending")


def test_remote_servers_connect_in_the_background_and_retry(monkeypatch):
    """A sleeping cloud node never blocks the engine start: the remote server retries until it answers, local ones start at once."""
    monkeypatch.setattr(mcp_host, "REMOTE_RETRY_SECONDS", 0.01)
    attempts, closed = [], []

    async def fake_open(self, conn):
        """Local server opens at once; the remote one fails twice (cold start) then answers."""
        attempts.append(conn.server_id)
        if conn.server_id == "payments" and attempts.count("payments") < 3:
            raise ConnectionError("cloud node still waking up")
        conn.session = object()
        conn.tools = [ToolInfo(server=conn.server_id, name="t", qualified_name=f"{conn.server_id}__t", risk=Risk.WRITE)]

    async def fake_close(self, conn):
        """Record which sessions were closed."""
        if conn.session is not None:
            closed.append(conn.server_id)
        conn.session = None

    monkeypatch.setattr(mcp_host.MCPHost, "_open", fake_open)
    monkeypatch.setattr(mcp_host.MCPHost, "_close", fake_close)
    host = mcp_host.MCPHost({"servers": {"workspace": {"transport": "stdio"}, "payments": {"transport": "http", "url": "{cloud}/mcp/documents"}}})

    async def scenario():
        """Start, let the remote server retry, then stop."""
        await host.start()
        started = host.tool("workspace__t") is not None and host.tool("payments__t") is None
        for _ in range(200):
            if host.tool("payments__t"):
                break
            await asyncio.sleep(0.01)
        await host.stop()
        return started

    assert asyncio.run(scenario()) is True, "the engine starts before the cloud node answers"
    assert attempts.count("payments") == 3 and sorted(closed) == ["payments", "workspace"]


def test_cloud_placeholder_comes_from_settings(monkeypatch):
    """`{cloud}` expands to AUTOPILOT_CLOUD_URL without a trailing slash."""
    monkeypatch.setenv("AUTOPILOT_CLOUD_URL", "https://cloud.example/")
    get_settings.cache_clear()
    assert expand("{cloud}/mcp/documents") == "https://cloud.example/mcp/documents"


def test_qualify_is_claude_safe():
    """Qualified names only use [a-zA-Z0-9_-] and stay within 64 chars."""
    assert qualify("workspace", "read_file") == "workspace__read_file"
    assert qualify("my.server", "do it!") == "my_server__do_it_"
    assert len(qualify("s" * 40, "t" * 40)) == 64


def test_result_to_text_flattens_blocks_and_errors():
    """Text, images and structured content become one string; is_error is kept."""
    blocks = [SimpleNamespace(type="text", text="hola"), SimpleNamespace(type="image", mime_type="image/png")]
    result = SimpleNamespace(content=blocks, is_error=True, structured_content=None)
    assert result_to_text(result) == ("hola\n[image image/png]", True)
    structured = SimpleNamespace(content=[], is_error=False, structured_content={"a": 1})
    assert result_to_text(structured) == ('{"a": 1}', False)


def test_child_env_carries_no_parent_secrets(monkeypatch):
    """Stdio servers only inherit allowlisted vars; secrets need an explicit registry entry."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("PATH", "C:/bin")
    env = build_child_env({"EXTRA": "1"})
    assert "ANTHROPIC_API_KEY" not in env
    assert env["PATH"] == "C:/bin" and env["EXTRA"] == "1"
    assert "AUTOPILOT_WORKSPACE_ROOTS" in env


def test_tool_timeout_per_server_is_capped(monkeypatch):
    """A server may raise its tool timeout (documents: several PDFs through Ignite API) within the configured ceiling."""
    assert tool_timeout({}) == TOOL_CALL_TIMEOUT_SECONDS
    assert tool_timeout({"tool_timeout_seconds": 900}) == 900
    assert tool_timeout({"tool_timeout_seconds": 99999}) == get_settings().max_tool_timeout_seconds == 1800
    monkeypatch.setenv("AUTOPILOT_MAX_TOOL_TIMEOUT_SECONDS", "600")
    get_settings.cache_clear()
    assert tool_timeout({"tool_timeout_seconds": 900}) == 600
    assert tool_timeout({"tool_timeout_seconds": "lots"}) == TOOL_CALL_TIMEOUT_SECONDS
