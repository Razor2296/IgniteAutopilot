"""Cloud runtime (Azure Container Apps / Google Cloud Run): token from env, cloud registry, Linux-safe connectors."""

import ast
import asyncio
import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp import ClientSession
from mcp import types as mcp_types
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.routing import Mount

from backend.core import settings
from backend.core.schemas import ApprovalDecision, EventType, RunState
from backend.integrations import watchers
from backend.integrations.activity import ActivityLog
from backend.integrations.notifier import render_activity
from backend.processes.conciliacion_pagos import gateway as payment_gateway
from backend.processors.runs import RunStore
from backend.tools import mcp_gateway
from backend.tools.mcp_gateway import MCPGateway
from backend.tools.mcp_host import MCPHost
from server import main as server

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder."""

WINDOWS_ONLY_MODULES = {"winreg", "pythoncom", "win32com", "pyodbc", "webview", "clr", "msvcrt"}
"""Imports that do not exist in the Linux container."""


def test_engine_token_from_env(monkeypatch):
    """AUTOPILOT_ENGINE_TOKEN (Key Vault ref in the cloud) wins over the token file."""
    monkeypatch.setenv("AUTOPILOT_ENGINE_TOKEN", "c" * 43)
    assert server.load_or_create_token() == "c" * 43


def test_short_env_token_fails_closed(monkeypatch):
    """A weak token from the environment stops the engine instead of being accepted."""
    monkeypatch.setenv("AUTOPILOT_ENGINE_TOKEN", "short")
    with pytest.raises(RuntimeError):
        server.load_or_create_token()


def test_registry_selected_by_env(monkeypatch):
    """AUTOPILOT_MCP_REGISTRY switches to the cloud registry (file name only, no path traversal)."""
    monkeypatch.setenv("AUTOPILOT_MCP_REGISTRY", "../../mcp_servers.cloud.json")
    registry = settings.load_mcp_registry()
    assert set(registry["servers"]) == {"email", "memory", "documents"}


def test_remote_mode_moves_the_payment_intake_to_the_cloud(monkeypatch):
    """Remote mode: `payments` reaches the cloud gateway with the engine token, local documents keep every other tool and
    reconcile what the cloud extracted; the overlay's documents entry is the desktop one except for that split."""
    monkeypatch.setenv("AUTOPILOT_RUNTIME_MODE", "remote")
    monkeypatch.setenv("AUTOPILOT_CLOUD_URL", "https://cloud.example/")
    settings.get_settings.cache_clear()
    servers = settings.load_mcp_registry()["servers"]
    payments, documents = servers["payments"], servers["documents"]
    assert payments["transport"] == "http" and payments["url"] == "{cloud}/mcp/documents" and payments["tools"] == ["process_payment_inbox"]
    assert payments["headers"]["X-Autopilot-Token"] == "{secret:AUTOPILOT_CLOUD_TOKEN}"
    assert payments["headers"]["Ocp-Apim-Subscription-Key"] == "{secret:AUTOPILOT_APIM_AUTOPILOT_KEY}"
    assert settings.SECRET_ENV_TO_VAULT["AUTOPILOT_CLOUD_TOKEN"] == "AUTOPILOT-ENGINE-TOKEN"
    for suffix in ("", ".remote", ".cloud"):
        registry = json.loads((APP_DIR / "config" / f"mcp_servers{suffix}.json").read_text(encoding="utf-8"))
        env = registry["servers"]["documents"]["env"]
        assert env["IGNITE_API_URL"].endswith(".azure-api.net/ignite")
        assert env["AUTOPILOT_APIM_IGNITE_KEY"] == "{secret:AUTOPILOT_APIM_IGNITE_KEY}"
    assert payments["tool_timeout_seconds"] < 240, "Container Apps ingress cuts requests at 240 s"
    assert payments["retry_tools"] == ["process_payment_inbox"], "only the idempotent inbox pass may auto-retry after reconnect"
    assert "watch" not in payments, "the intake runs only at the scheduled times or on demand (owner decision 2026-11-11)"
    assert documents["exclude_tools"] == [
        "process_payment_inbox", "publish_reconciliation_mirrors", "retry_reconciliation_test_mirror",
    ]
    assert [w["tool"] for w in documents["watch"]] == ["process_inbox", "contracts_due"]
    schedule = settings.load_mcp_registry()["schedules"]["payment_reconciliation"]
    assert schedule["steps"] == [
        "payments__process_payment_inbox", "documents__reconcile_flow", "mirror__publish_reconciliation_mirrors",
    ], "cloud intake, PC reconcile, then cloud dashboard publish"
    assert schedule["at"] == "reconcile_times" and schedule["catch_up"] is True
    mirror = servers["mirror"]
    assert mirror["transport"] == "http" and mirror["url"] == "{cloud}/mcp/documents"
    assert mirror["tools"] == ["publish_reconciliation_mirrors", "retry_reconciliation_test_mirror"]
    assert mirror["retry_tools"] == ["publish_reconciliation_mirrors", "retry_reconciliation_test_mirror"]
    desktop = json.loads((APP_DIR / "config" / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]["documents"]
    strip = lambda entry: {k: v for k, v in entry.items() if k not in ("watch", "exclude_tools")}  # noqa: E731
    assert strip(documents) == strip(desktop)
    assert {k: v for k, v in servers.items() if k not in ("payments", "documents", "mirror")} == {
        k: v for k, v in json.loads((APP_DIR / "config" / "mcp_servers.json").read_text(encoding="utf-8"))["servers"].items() if k != "documents"}


def test_remote_mode_without_a_cloud_url_stays_local(monkeypatch):
    """A missing AUTOPILOT_CLOUD_URL never leaves the user without the payment intake."""
    monkeypatch.setenv("AUTOPILOT_RUNTIME_MODE", "remote")
    monkeypatch.setenv("AUTOPILOT_CLOUD_URL", "")
    settings.get_settings.cache_clear()
    servers = settings.load_mcp_registry()["servers"]
    assert "payments" not in servers and "exclude_tools" not in servers["documents"]


def test_the_cloud_image_serves_the_intake_around_the_clock():
    """The image forces local mode for itself, exposes documents, scans with ClamAV; ACA scales to zero (POC cost) with 2 GiB."""
    root = APP_DIR.parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "AUTOPILOT_RUNTIME_MODE=local" in dockerfile and "AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent" in dockerfile
    assert "clamav" in dockerfile and "freshclam" in dockerfile
    aca = (root / "scripts" / "ci" / "deploy-autopilot-aca.sh").read_text(encoding="utf-8")
    assert "--min-replicas 0" in aca and "--max-replicas 1" in aca
    assert "--min-replicas 1" not in aca and "--memory 2.0Gi" in aca
    assert "AUTOPILOT_RUNTIME_MODE=local" in aca
    assert "AUTOPILOT_APPROVAL_OWNERS:AUTOPILOT-APPROVAL-OWNERS" in aca.split("OPTIONAL=(")[0]
    assert '"${RESOURCES[@]}" --set-env-vars' in aca, "updates apply the same scale settings"
    cloudrun = (root / "scripts" / "ci" / "deploy-autopilot-cloudrun.sh").read_text(encoding="utf-8")
    assert "AUTOPILOT_RUNTIME_MODE=local" in cloudrun
    assert "AUTOPILOT_MCP_WATCHES_ENABLED=false" in cloudrun, "Cloud Run throttles CPU between requests: a watcher there would sit on the lease"
    assert "AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent" in cloudrun
    aca = (root / "scripts" / "ci" / "deploy-autopilot-aca.sh").read_text(encoding="utf-8")
    assert '"AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent"' in aca


def test_cloud_identity_foundry_roles_come_from_config():
    """Deploy grants Foundry roles from modules.json on the project named in autopilot.env."""
    root = APP_DIR.parent
    deploy = (root / "scripts" / "ci" / "deploy-autopilot-aca.sh").read_text(encoding="utf-8")
    modules = json.loads((APP_DIR / "config" / "modules.json").read_text(encoding="utf-8"))
    env = (APP_DIR / "config" / "autopilot.env").read_text(encoding="utf-8")
    roles = modules["foundry_reconciliation"]["required_role_definitions"]
    endpoint = next(line.split("=", 1)[1].strip() for line in env.splitlines() if line.startswith("AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT="))
    account = endpoint.removeprefix("https://").split(".", 1)[0]
    project = endpoint.rstrip("/").rsplit("/", 1)[-1]
    assert roles and all(item["name"] and item["id"] for item in roles)
    assert modules["foundry_reconciliation"]["role_scope_template"]
    assert "AUTOPILOT_FOUNDRY_PROJECT_ENDPOINT" in deploy
    assert "required_role_definitions" in deploy and "role_scope_template" in deploy
    assert "mapfile" not in deploy and "print(" not in deploy
    assert account not in deploy and project not in deploy
    assert "Microsoft.CognitiveServices" not in deploy
    assert all(item["id"] not in deploy and item["name"] not in deploy for item in roles)
    logger.info("Foundry role grant reads configuration")


def test_watches_can_be_switched_off_per_node(monkeypatch):
    """AUTOPILOT_MCP_WATCHES_ENABLED=false builds no MCP tool watches (Cloud Run); the default keeps them."""
    host = SimpleNamespace(registry={"servers": {"documents": {"watch": [{"tool": "process_payment_inbox", "interval_seconds": 300}]}}})
    assert len(watchers.mcp_watches(None, host)) == 1
    monkeypatch.setenv("AUTOPILOT_MCP_WATCHES_ENABLED", "false")
    settings.get_settings.cache_clear()
    assert watchers.mcp_watches(None, host) == []


class FakeHost:
    """Host stand-in with one connected server and one tool."""

    def __init__(self) -> None:
        """Expose `documents/process_payment_inbox`."""
        self.calls = []

    def server_tools(self, server_id):
        """The tool definition with its annotations."""
        return [mcp_types.Tool(name="process_payment_inbox", description="Run the flow", inputSchema={"type": "object", "properties": {}},
                               annotations=mcp_types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))]

    async def call_server_tool(self, server_id, name, arguments):
        """Answer like the documents server."""
        self.calls.append((server_id, name, arguments))
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="Payment flow:\n✉ accepted")])


def test_gateway_oauth_probes_return_a_string_error_without_requiring_the_token():
    """Cursor's OAuth discovery must get RFC-shaped JSON (error: string), not FastAPI detail / validation arrays."""
    gateway = MCPGateway(FakeHost(), ["agent"], lambda: "t" * 43)
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Hit well-known and authorize paths without a token."""
        await gateway.start()
        try:
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://cloud") as client:
                well_known = await client.get("/mcp/agent/.well-known/oauth-authorization-server")
                authorize = await client.get("/mcp/agent/authorize")
            return well_known, authorize
        finally:
            await gateway.stop()

    well_known, authorize = asyncio.run(scenario())
    assert well_known.status_code == 404 and authorize.status_code == 404
    for response in (well_known, authorize):
        body = response.json()
        assert isinstance(body.get("error"), str) and body["error"] == "invalid_request"
        assert "X-Autopilot-Token" in body.get("error_description", "")


def test_engine_root_oauth_probes_return_a_string_error():
    """Cursor Customize probes `/.well-known/...` on the host root; FastAPI must not answer with `detail` only."""

    async def scenario():
        """Hit host-root discovery paths on the engine app (middleware, no gateway mount needed)."""
        transport = httpx2.ASGITransport(app=server.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://engine") as client:
            well_known = await client.get("/.well-known/oauth-authorization-server")
            authorize = await client.get("/authorize")
            health = await client.get("/health")
        return well_known, authorize, health

    well_known, authorize, health = asyncio.run(scenario())
    assert health.status_code == 200 and health.json().get("ok") is True
    for response in (well_known, authorize):
        assert response.status_code == 404
        body = response.json()
        assert isinstance(body.get("error"), str) and body["error"] == "invalid_request"
        assert "detail" not in body


def test_gateway_accepts_authorization_bearer_as_token_alias():
    """MCP clients that only send Authorization: Bearer still reach the agent tools."""
    gateway = MCPGateway(FakeHost(), ["agent"], lambda: "t" * 43, {
        "list_tasks": lambda _arguments: [],
    })
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Initialize over Bearer auth and list tools."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"Authorization": "Bearer " + ("t" * 43)},
                timeout=30,
            )
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return (await session.list_tools()).tools
        finally:
            await gateway.stop()

    tools = asyncio.run(scenario())
    assert "list_tasks" in {tool.name for tool in tools}


def test_gateway_serves_the_cloud_tools_to_a_desktop_with_the_token():
    """A desktop MCP client lists the cloud tool with its annotations and calls it; no token = 401, unknown server = 404."""
    host = FakeHost()
    gateway = MCPGateway(host, ["documents"], lambda: "t" * 43)
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Start the gateway, talk to it over streamable HTTP, stop it."""
        await gateway.start()
        try:
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://cloud") as bare:
                assert (await bare.post("/mcp/documents", json={})).status_code == 401
                assert (await bare.post("/mcp/other", json={}, headers={"X-Autopilot-Token": "t" * 43})).status_code == 404
            client = httpx2.AsyncClient(transport=transport, headers={"X-Autopilot-Token": "t" * 43}, timeout=30)
            async with client, streamable_http_client("http://cloud/mcp/documents", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                result = await session.call_tool("process_payment_inbox", {})
            return tools, result
        finally:
            await gateway.stop()

    tools, result = asyncio.run(scenario())
    assert [t.name for t in tools] == ["process_payment_inbox"] and tools[0].annotations.destructive_hint is False
    assert result.content[0].text == "Payment flow:\n✉ accepted" and host.calls == [("documents", "process_payment_inbox", {"initiator": "mcp"})]


def test_gateway_exposes_autopilot_agent_tools_with_policy_annotations(monkeypatch):
    """The agent MCP server starts runs, supervises them, and accepts one explicit decision for a waiting call."""
    owner = "o" * 43
    digest = hashlib.sha256(owner.encode()).hexdigest()
    monkeypatch.setattr(mcp_gateway, "get_secret", lambda _: json.dumps({"reviewer": digest}))
    host = FakeHost()
    calls = []

    async def start_task(arguments):
        """Return a sample run and record its requested task."""
        calls.append(("start_task", arguments))
        return {"run_id": "run_123456", "state": "running"}

    async def list_tasks(arguments):
        """Return the live task list."""
        calls.append(("list_tasks", arguments))
        return [{"run_id": "run_123456", "state": "running"}]

    async def get_task(arguments):
        """Return run events from the requested cursor."""
        calls.append(("get_task", arguments))
        return {"run_id": arguments["run_id"], "events": []}

    async def decide_task(arguments):
        """Record one explicit decision for a call that is already waiting."""
        calls.append(("decide_task", arguments))
        return {"run_id": arguments["run_id"], "call_id": arguments["call_id"], "approved": arguments["approved"]}

    async def cancel_task(arguments):
        """Mark the requested run as cancelled."""
        calls.append(("cancel_task", arguments))
        return {"run_id": arguments["run_id"], "cancelled": True}

    gateway = MCPGateway(host, ["agent"], lambda: "t" * 43, {
        "start_task": start_task,
        "list_tasks": list_tasks,
        "get_task": get_task,
        "decide_task": decide_task,
        "cancel_task": cancel_task,
    })
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Discover all agent tools and invoke task lifecycle operations over MCP HTTP."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                        headers={"X-Autopilot-Token": "t" * 43}, timeout=30)
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                denied = await session.call_tool("decide_task", {"run_id": "run_123456", "call_id": "call_123456", "approved": True})
                assert denied.is_error and not calls
                client.headers["X-Autopilot-Owner-Token"] = owner
                results = [await session.call_tool("start_task", {"task": "resume a report"}),
                           await session.call_tool("list_tasks", {}),
                           await session.call_tool("get_task", {"run_id": "run_123456", "after": 2}),
                           await session.call_tool("decide_task", {"run_id": "run_123456", "call_id": "call_123456", "approved": True}),
                           await session.call_tool("cancel_task", {"run_id": "run_123456"})]
            return tools, results
        finally:
            await gateway.stop()

    tools, results = asyncio.run(scenario())
    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {"start_task", "list_tasks", "get_task", "decide_task", "cancel_task", "upload_file", "reconciliation_status"}
    assert by_name["start_task"].annotations.open_world_hint is True
    assert by_name["upload_file"].annotations.open_world_hint is True
    assert by_name["reconciliation_status"].annotations.read_only_hint is True
    assert "upload_ids" in by_name["start_task"].input_schema["properties"]
    assert by_name["decide_task"].annotations.destructive_hint is True
    assert by_name["decide_task"].annotations.open_world_hint is False
    assert "approve_for_me" not in by_name["decide_task"].input_schema["properties"]
    assert "reviewer" in by_name["decide_task"].input_schema["properties"]
    assert by_name["cancel_task"].annotations.destructive_hint is True
    assert "approve_for_me" not in by_name["start_task"].input_schema["properties"]
    assert all(not result.is_error for result in results)
    assert [name for name, _ in calls] == ["start_task", "list_tasks", "get_task", "decide_task", "cancel_task"]
    assert calls[0][1] == {"task": "resume a report"}
    assert calls[2][1] == {"run_id": "run_123456", "after": 2}


def test_loopback_decide_task_uses_local_owner_when_header_missing():
    """A desktop MCP client without an owner header can still vote via the saved local credential."""
    host = FakeHost()
    calls = []

    async def decide_task(arguments):
        """Record the decision once a local owner was resolved."""
        calls.append(("decide_task", arguments, mcp_gateway.approval_actor.get()))
        return {"run_id": arguments["run_id"], "call_id": arguments["call_id"], "approved": True}

    gateway = MCPGateway(
        host, ["agent"], lambda: "t" * 43,
        agent_handlers={"decide_task": decide_task},
        local_owner=lambda reviewer: "julian" if reviewer in ("", "julian") else "",
    )
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Call decide_task with only the engine token and a named reviewer."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"X-Autopilot-Token": "t" * 43},
                timeout=30,
            )
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                denied = await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor"},
                )
                ok = await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "julian",
                     "reason": "Checked"},
                )
            return denied, ok
        finally:
            await gateway.stop()

    denied, ok = asyncio.run(scenario())
    assert denied.is_error
    assert not ok.is_error
    assert calls == [("decide_task",
                      {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "julian",
                       "reason": "Checked"},
                      "julian")]


def test_loopback_named_reviewer_overrides_session_owner_header(monkeypatch):
    """A loopback client that already sent one owner token can still vote as a named reviewer."""
    host = FakeHost()
    calls = []
    julian = "j" * 43
    digest = hashlib.sha256(julian.encode()).hexdigest()
    monkeypatch.setattr(mcp_gateway, "get_secret", lambda _: json.dumps({"julian": digest}))

    async def decide_task(arguments):
        """Record the decision once the named reviewer was resolved."""
        calls.append(("decide_task", arguments, mcp_gateway.approval_actor.get()))
        return {"run_id": arguments["run_id"], "call_id": arguments["call_id"], "approved": True}

    gateway = MCPGateway(
        host, ["agent"], lambda: "t" * 43,
        agent_handlers={"decide_task": decide_task},
        local_owner=lambda reviewer: reviewer if reviewer in ("julian", "razor") else "",
    )
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Call decide_task with Julian's owner header and Razor's alias."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"X-Autopilot-Token": "t" * 43, "X-Autopilot-Owner-Token": julian},
                timeout=30,
            )
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor",
                     "reason": "Checked"},
                )
        finally:
            await gateway.stop()

    result = asyncio.run(scenario())
    assert not result.is_error
    assert calls == [("decide_task",
                      {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor",
                       "reason": "Checked"},
                      "razor")]


def test_loopback_named_reviewer_still_requires_a_saved_credential(monkeypatch):
    """Loopback keeps rejecting a named reviewer when no saved credential resolves that alias."""
    host = FakeHost()
    calls = []
    julian = "j" * 43
    monkeypatch.setattr(mcp_gateway, "get_secret", lambda _: json.dumps({
        "julian": hashlib.sha256(julian.encode()).hexdigest(),
        "razor": hashlib.sha256(("r" * 43).encode()).hexdigest(),
    }))

    async def decide_task(arguments):
        """Record a loopback decision only after the saved credential was resolved."""
        calls.append(("decide_task", arguments, mcp_gateway.approval_actor.get()))
        return {"run_id": arguments["run_id"], "call_id": arguments["call_id"], "approved": True}

    gateway = MCPGateway(
        host, ["agent"], lambda: "t" * 43,
        agent_handlers={"decide_task": decide_task},
        local_owner=lambda _reviewer: "",
    )
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Call decide_task with Julian's owner header and Razor's alias on loopback."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"X-Autopilot-Token": "t" * 43, "X-Autopilot-Owner-Token": julian},
                timeout=30,
            )
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor",
                     "reason": "Checked"},
                )
        finally:
            await gateway.stop()

    result = asyncio.run(scenario())
    assert result.is_error
    assert calls == []


def test_hosted_session_token_records_a_provisioned_reviewer(monkeypatch):
    """A hosted session token can record Julian and Razor as distinct provisioned reviewers."""
    host = FakeHost()
    calls = []
    julian = "j" * 43
    razor = "r" * 43
    monkeypatch.setattr(mcp_gateway, "get_secret", lambda _: json.dumps({
        "julian": hashlib.sha256(julian.encode()).hexdigest(),
        "razor": hashlib.sha256(razor.encode()).hexdigest(),
    }))

    async def decide_task(arguments):
        """Record a hosted decision after the session owner token was accepted."""
        calls.append(("decide_task", arguments, mcp_gateway.approval_actor.get()))
        return {"run_id": arguments["run_id"], "call_id": arguments["call_id"], "approved": True}

    gateway = MCPGateway(
        host, ["agent"], lambda: "t" * 43,
        agent_handlers={"decide_task": decide_task},
        local_owner=lambda _reviewer: "",
        hosted_session_reviewer=True,
    )
    app = Starlette(routes=[Mount("/mcp", app=gateway)])

    async def scenario():
        """Call decide_task with Julian's session token as Julian, then as Razor, then as an unknown alias."""
        await gateway.start()
        try:
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"X-Autopilot-Token": "t" * 43, "X-Autopilot-Owner-Token": julian},
                timeout=30,
            )
            async with client, streamable_http_client("http://cloud/mcp/agent", http_client=client) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                first = await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "julian",
                     "reason": "Checked"},
                )
                second = await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_y", "approved": True, "reviewer": "razor",
                     "reason": "Checked"},
                )
                unknown = await session.call_tool(
                    "decide_task",
                    {"run_id": "proposal_x", "call_id": "call_z", "approved": True, "reviewer": "other",
                     "reason": "Checked"},
                )
            return first, second, unknown
        finally:
            await gateway.stop()

    first, second, unknown = asyncio.run(scenario())
    assert not first.is_error
    assert not second.is_error
    assert unknown.is_error
    assert calls == [
        ("decide_task",
         {"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "julian",
          "reason": "Checked"},
         "julian"),
        ("decide_task",
         {"run_id": "proposal_x", "call_id": "call_y", "approved": True, "reviewer": "razor",
          "reason": "Checked"},
         "razor"),
    ]


def test_mcp_agent_start_cannot_auto_approve(monkeypatch):
    """Every MCP-created run starts with the regular approval gate enabled."""
    captured = {}

    async def fake_start(request):
        """Capture the validated RunRequest instead of starting an LLM task."""
        captured["request"] = request
        return {"run_id": "run_123456"}

    monkeypatch.setattr(server, "start_run", fake_start)
    result = asyncio.run(server._mcp_start_task({"task": "edit a file", "approve_for_me": True}))
    assert result == {"run_id": "run_123456"}
    assert captured["request"].approve_for_me is False


def test_mcp_agent_staged_file_is_passed_as_a_run_attachment(monkeypatch):
    """Resolve opaque Blob references on the server before starting the agent."""
    received = []

    def materialize(ids):
        """Return a server-local file attachment for the requested ID."""
        assert ids == ["invoice-id"]
        return [{"path": "/data/uploads/invoice.pdf", "name": "invoice.pdf", "kind": "file"}]

    async def start(request):
        """Capture the actual validated request."""
        received.extend(request.attachments)
        return {"run_id": "run_123456"}

    monkeypatch.setattr(server, "materialize_uploads", materialize)
    monkeypatch.setattr(server, "start_run", start)
    assert asyncio.run(server._mcp_start_task({"task": "reconcile", "upload_ids": ["invoice-id"]})) == {"run_id": "run_123456"}
    assert [attachment.path for attachment in received] == ["/data/uploads/invoice.pdf"]


def test_mcp_reads_reconciliation_history_without_live_task_state(monkeypatch):
    """Fetch completed business runs through the shared Documents connector."""
    async def call(name, arguments):
        """Return one persisted run from the Documents connector."""
        assert name == "documents__reconciliation_status"
        return json.dumps([{"id": arguments["reconciliation_id"], "report_ready": True}]), False

    monkeypatch.setattr(server.engine, "host", SimpleNamespace(call=call), raising=False)
    args = {"reconciliation_id": "eb04841b-edc2-427a-a795-9987735453e8"}
    assert asyncio.run(payment_gateway.status(server.engine.host, args)) == {
        "runs": [{"id": args["reconciliation_id"], "report_ready": True}],
    }


def test_cursor_and_example_mcp_clients_source_owner_token_from_env():
    """Cursor and Ignite Chat MCP configs forward the owner header from env refs, never literals."""
    root = APP_DIR.parent
    cursor = json.loads((root / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    example = json.loads((root / "docs" / "mcp-clients" / "cursor-ignite-chat.mcp.example.json").read_text(encoding="utf-8"))
    assert cursor["mcpServers"] == example["mcpServers"]
    assert set(cursor["mcpServers"]) == {"ignite-autopilot"}
    for config in (cursor, example):
        assert config["mcpServers"]["ignite-autopilot"]["url"].endswith(".azure-api.net/autopilot/mcp/agent")
        assert config["mcpServers"]["ignite-autopilot"]["headers"]["Ocp-Apim-Subscription-Key"] == "${env:AUTOPILOT_APIM_AUTOPILOT_KEY}"
        headers = config["mcpServers"]["ignite-autopilot"]["headers"]
        assert headers["X-Autopilot-Token"].startswith("${env:")
        assert headers["X-Autopilot-Owner-Token"] == "${env:AUTOPILOT_OWNER_TOKEN}"
        assert not any(value and "${" not in value for value in headers.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_saved_proposal_after_restart(monkeypatch, approved):
    """No old agent session or arbitrary tool is replayed after a restart."""
    reference = "eb04841b-edc2-427a-a795-9987735453e8"
    pending = {"run_id": "proposal_" + reference, "call_id": "review_123456"}
    calls = []

    async def call(name, arguments):
        """Return the saved decision reference until one owner has claimed it."""
        if name == "documents__reconciliation_status":
            assert arguments in ({"reconciliation_id": reference}, {"pending_only": True, "limit": 20})
            return json.dumps([{"id": reference, "is_test": True, "pending_decision": None if calls else pending,
                                "approval_call": pending["call_id"], "started_at": "2026-12-14", "message": "Proposal"}]), False
        calls.append((name, arguments))
        return "Recorded", False

    monkeypatch.setattr(server.engine, "runs", RunStore(), raising=False)
    monkeypatch.setattr(server.engine, "host", SimpleNamespace(call=call), raising=False)
    context = mcp_gateway.approval_actor.set("reviewer")
    try:
        tasks = await server._mcp_list_tasks({"include_saved": True})
        assert tasks[0]["pending_calls"] == [pending["call_id"]]
        assert (await server._mcp_get_task({"run_id": tasks[0]["run_id"]}))["reconciliation_id"] == reference
        request = {**pending, "approved": approved, "reason": "Checked"}
        with pytest.raises(ValueError):
            await server._mcp_decide_task({**request, "call_id": "another"})
        assert not calls
        result = await server._mcp_decide_task(request)
        assert result["approved"] is approved
        with pytest.raises(ValueError):
            await server._mcp_decide_task(request)
        assert calls == [("documents__approve_reconciliation_test", {
            "run_id": reference, "call_id": pending["call_id"], "decision": "approve" if approved else "reject", "actor": "reviewer", "reason": "Checked"})]
    finally:
        mcp_gateway.approval_actor.reset(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_mcp_saved_recommendation(monkeypatch, approved):
    """Only the identified case can record the owner's reason without releasing payments."""
    reference = "eb04841b-edc2-427a-a795-9987735453e8"
    pair = {"run_id": "review_" + reference, "call_id": "case-1"}
    row = {"id": reference, "is_test": False, "pending_decisions": [pair], "started_at": "2026-12-15",
           "review_cases": {"case-1": {"invoice_number": "INV-1"}}}
    monkeypatch.setattr(payment_gateway, "status", AsyncMock(return_value={"runs": [row]}))
    host = SimpleNamespace(call=AsyncMock(return_value=("Recorded", False)))
    monkeypatch.setattr(server.engine, "host", host, raising=False)
    token = mcp_gateway.approval_actor.set("owner")
    try:
        task = await server._mcp_get_task({"run_id": pair["run_id"]})
        assert task["pending_decisions"] == [pair]
        with pytest.raises(ValueError):
            await server._mcp_decide_task({**pair, "approved": approved})
        result = await server._mcp_decide_task({**pair, "approved": approved, "reason": "Checked"})
        assert result["recommendation_only"]
        host.call.assert_awaited_once_with("documents__record_reconciliation_review", {
            "reconciliation_id": reference, "case_id": "case-1", "actor": "owner",
            "decision": "approve" if approved else "reject", "reason": "Checked",
        })
    finally:
        mcp_gateway.approval_actor.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("is_test", [True, False])
async def test_desktop_decides_saved_proposal_once(monkeypatch, approved, is_test):
    """A desktop card consumes the same saved reference as chat and cannot replay it."""
    reference = "eb04841b-edc2-427a-a795-9987735453e8"
    pending = {"run_id": "proposal_" + reference, "call_id": "review_123456"}
    status = AsyncMock(side_effect=[{"runs": [{"id": reference, "is_test": is_test, "pending_decision": pending}]}, {"runs": []}])
    host = SimpleNamespace(call=AsyncMock(return_value=("Recorded", False)))
    monkeypatch.setattr(payment_gateway, "status", status)
    monkeypatch.setattr(server.engine, "host", host, raising=False)
    monkeypatch.setattr(server.engine, "gateway", None, raising=False)
    monkeypatch.setattr(server, "desktop_owner", lambda token: "reviewer")
    result = await server.decide(**pending, decision=ApprovalDecision(approved=approved, reason="Checked"), request=None)
    assert result["approved"] is approved
    assert host.call.await_args.args[1]["actor"] == "reviewer"
    if not is_test:
        assert host.call.await_args.args[0] == "documents__decide_reconciliation"
        assert host.call.await_args.args[1]["call_id"] == pending["call_id"]
    token = mcp_gateway.approval_actor.set("owner")
    try:
        with pytest.raises(ValueError):
            await server._mcp_decide_task({**pending, "approved": not approved})
    finally:
        mcp_gateway.approval_actor.reset(token)
    host.call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "label"), [
    ("pending", "Pendiente de aprobación"), ("confirming", "Pendiente de confirmación"),
    ("approved", "Aprobada"), ("rejected", "Rechazada"),
])
async def test_documents_decision_notification(tmp_path, state, label):
    """Only persisted transitions produce a business email, even through a forwarding host."""
    activity = ActivityLog(None, None, tmp_path / "activity.db")
    activity.record = AsyncMock()
    host = MCPHost({})
    host.on_decision = activity.record_decision
    tool = "documents__reconcile_payments" if state == "pending" else "documents__approve_reconciliation_test"
    report = tmp_path / "example.xlsx"
    report.write_bytes(b"test")
    payload = json.dumps({"state": state, "language": "es", "invoices": ["INV-1"], "review": False,
                          "report": str(report), "process_hash": "abc123456789", "started_at": "2026-12-14T19:40:00"})
    response = mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="ok\nAUTOPILOT_DECISION_EVENT=" + payload)])
    conn = SimpleNamespace(config={})
    await host._dispatch_decision(conn, tool, response.model_copy(update={"is_error": True}))
    await host._dispatch_decision(conn, tool, response)
    await host._dispatch_decision(conn, tool, response)
    activity.record.assert_awaited_once()
    subject, plain, body, files = render_activity(activity.record.await_args.args[0])
    assert label in subject and label in plain and label in body
    for rendered in (subject, plain, body):
        assert "#abc123456789" in rendered and "14 dic 2026" in rendered
    assert "INV-1" in plain and "INV-1" in body
    assert "Solicitud" not in body and "Acciones" not in plain and "AUTOPILOT_" not in body
    assert files == ([report] if state == "approved" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["documents__process_payment_inbox", "payments__process_payment_inbox"])
async def test_inbox_delivery_recovers_once(tmp_path, tool):
    """Consume the intake marker once, then retry the saved message after restarting."""
    path = tmp_path / "activity.db"
    mail = SimpleNamespace(recipient="owner@example.invalid", notify=AsyncMock(side_effect=[False, True]))
    log = ActivityLog(None, mail, path)
    host = MCPHost({})
    host.on_decision = log.record_decision
    event = {"state": "pending", "review": False, "operational": True, "invoices": [], "batch_id": "batch-one",
             "run_id": "run-one", "process_hash": "0123456789ab", "started_at": "2026-12-14T19:40:00",
             "items": [{"outcome": "not_in_registry", "invoice_number": "F-1", "invoice_total": 23, "currency": "PEN"},
                       {"outcome": "no_charge", "invoice_number": "F-2", "invoice_total": 0, "currency": "PEN"},
                       {"outcome": "bank_charge", "payment_reference": "fee", "payment_amount": 2, "currency": "PEN"}]}
    for _ in range(2):
        block = mcp_types.TextContent(type="text", text="ok\nAUTOPILOT_DECISION_EVENT=" + json.dumps(event))
        response = mcp_types.CallToolResult(content=[block])
        await host._dispatch_decision(SimpleNamespace(config={}), tool, response)
        assert response.content[0].text == "ok"
    assert await log.deliver_next()
    assert not await log.deliver_next()
    with sqlite3.connect(path) as db:
        db.execute("update decision_mail set due=0")
    restarted = ActivityLog(None, mail, path)
    mail.recipient = "other@example.invalid"
    assert not await restarted.deliver_next()
    mail.recipient = "owner@example.invalid"
    assert await restarted.deliver_next()
    assert not await restarted.deliver_next()
    assert mail.notify.await_count == 2
    first, second = (call.args[0] for call in mail.notify.await_args_list)
    assert first.at == second.at
    subject, plain, html, files = render_activity(second)
    assert "Requiere atención" in subject and not files
    for output in (plain, html):
        for value in ("#0123456789ab", "batch-one", "14 dic 2026", "Facturas fuera del ERP", "F-1", "F-2", "fee"):
            assert value in output
    assert sum(record["emailed"] for record in restarted.list()) == 1


@pytest.mark.asyncio
async def test_decision_supersedes_pending_mail(tmp_path):
    """A delayed or replayed pending event cannot replace a final decision."""
    mail = SimpleNamespace(recipient="owner@example.invalid", notify=AsyncMock(return_value=True))
    log = ActivityLog(None, mail, tmp_path / "activity.db")
    event = {"state": "pending", "review": False, "operational": True, "invoices": [], "process_hash": "abc123456789"}
    await log.record_decision("documents__process_payment_inbox", event)
    await log.record_decision("documents__decide_reconciliation", {**event, "state": "rejected"})
    await log.record_decision("documents__process_payment_inbox", event)
    assert await log.deliver_next()
    assert not await log.deliver_next()
    assert mail.notify.await_args.args[0].run_notification.decision_status == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("practice", [True, False])
async def test_first_vote_keeps_proposal_open(monkeypatch, practice):
    """An accepted vote is not a completed proposal, including after a restart."""
    reference = "eb04841b-edc2-427a-a795-9987735453e8"
    pair = {"run_id": "proposal_" + reference, "call_id": "first-vote"}
    row = {"id": reference, "is_test": practice, "pending_decision": pair}
    monkeypatch.setattr(payment_gateway, "status", AsyncMock(return_value={"runs": [row]}))
    host = SimpleNamespace(call=AsyncMock(return_value=("Recorded\nAUTOPILOT_CONFIRMATION_REQUIRED=true", False)))
    monkeypatch.setattr(server.engine, "host", host, raising=False)
    result = await payment_gateway.decide_saved(server.engine.host, server.MCPDecideTaskRequest(**pair, approved=True, reason="Checked"), "one")
    assert result["confirmation_required"] and result["state"] == server.RunState.WAITING_APPROVAL.value
    assert host.call.await_args.args[1]["call_id"] == pair["call_id"]


def test_mcp_agent_lists_reads_and_cancels_live_runs(monkeypatch):
    """Expose live run events and cancel pending approvals through the MCP callbacks."""
    runs = RunStore()
    monkeypatch.setattr(server.engine, "runs", runs, raising=False)
    run = runs.create("thr_123456")
    run.emit(EventType.STATUS, state="running")
    run.emit(EventType.ASSISTANT_TEXT, text="working")
    listed = asyncio.run(server._mcp_list_tasks({}))
    snapshot = asyncio.run(server._mcp_get_task({"run_id": run.run_id, "after": 1}))
    assert [item["run_id"] for item in listed] == [run.run_id]
    assert [event["seq"] for event in snapshot["events"]] == [1]

    async def cancel_with_approval():
        """Cancel a task waiting on approval and verify the pending future is denied."""
        approval = asyncio.get_running_loop().create_future()
        run.approvals["call_123456"] = approval
        run.state = RunState.WAITING_APPROVAL
        result = await server._mcp_cancel_task({"run_id": run.run_id})
        return result, approval

    cancelled, approval = asyncio.run(cancel_with_approval())
    assert cancelled["cancelled"] is True and run.cancelled is True
    assert approval.result() is False


def test_owner_token_is_unique_and_separate_from_engine(monkeypatch):
    """Invalid and ambiguous owner mappings must fail closed."""
    token = b"r" * 43
    digest = hashlib.sha256(token).hexdigest()
    headers = [(mcp_gateway.OWNER_HEADER, token)]
    for config in ("", "{", "[]", json.dumps({"first": digest, "second": digest})):
        monkeypatch.setattr(mcp_gateway, "get_secret", lambda _, value=config: value)
        assert not mcp_gateway.owner_identity(headers, "engine")
    monkeypatch.setattr(mcp_gateway, "get_secret", lambda _: json.dumps({"reviewer": digest}))
    assert not mcp_gateway.owner_identity(headers * 2, "engine")
    assert not mcp_gateway.owner_identity(headers, token.decode())
    assert mcp_gateway.owner_identity(headers, "engine") == "reviewer"


def test_mcp_decide_task_records_only_a_waiting_call(monkeypatch):
    """An explicit MCP decision resolves the same future as the Approve button and cannot invent one."""
    runs = RunStore()
    monkeypatch.setattr(server.engine, "runs", runs, raising=False)
    run = runs.create("thr_123456")

    async def decide():
        """Approve the waiting call, then reject a second attempt for the same call."""
        approval = asyncio.get_running_loop().create_future()
        run.approvals["call_123456"] = approval
        run.state = RunState.WAITING_APPROVAL
        listed = await server._mcp_list_tasks({})
        with pytest.raises(PermissionError):
            await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": True})
        mcp_gateway.approval_actor.set("reviewer")
        with pytest.raises(PermissionError):
            await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": True,
                                           "reviewer": "razor"})
        with pytest.raises(ValueError):
            await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": "yes"})
        with pytest.raises(ValueError):
            await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": True, "approve_for_me": True})
        result = await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": True})
        try:
            await server._mcp_decide_task({"run_id": run.run_id, "call_id": "call_123456", "approved": True})
        except ValueError as exc:
            return listed, result, approval, str(exc)
        return listed, result, approval, ""

    listed, result, approval, rejected = asyncio.run(decide())
    assert listed[0]["pending_calls"] == ["call_123456"]
    assert result == {"run_id": run.run_id, "call_id": "call_123456", "approved": True,
                      "state": RunState.RUNNING.value, "decision_recorded": True}
    assert approval.result() is True
    assert rejected == "no pending approval for this call"


def _module_imports(module: str) -> set[str]:
    """Top-level names imported by an app module and, recursively, by the app modules it imports."""
    seen: set[str] = set()
    pending = [module]
    names: set[str] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        path = APP_DIR / (current.replace(".", "/") + ".py")
        if not path.is_file():
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for target in targets:
                names.add(target.split(".")[0])
                if target.startswith(("backend", "mcp_servers", "server")):
                    pending.append(target)
    return names


def test_cloud_connectors_and_engine_import_on_linux():
    """The engine and every connector in the cloud registry avoid Windows-only modules."""
    registry = json.loads((APP_DIR / "config" / "mcp_servers.cloud.json").read_text(encoding="utf-8"))
    modules = ["server.main"] + [spec["args"][-1] for spec in registry["servers"].values()]
    for module in modules:
        bad = _module_imports(module) & WINDOWS_ONLY_MODULES
        assert not bad, f"{module} imports Windows-only {bad}"


@pytest.mark.asyncio
@pytest.mark.parametrize("operational", [True, False])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_approval_mirrors_without_notification_handler(monkeypatch, operational, confirmed):
    """Publish once and expose the cloud result even on a host without mail."""
    host = MCPHost({})
    monkeypatch.setattr(host, "tool", lambda name: True)
    publish = AsyncMock(return_value=("AUTOPILOT_AZURE_MIRROR=confirmed" if confirmed else "pending", False))
    monkeypatch.setattr(host, "call", publish)
    event = {"publish_id": "one", "state": "approved", "language": "en", "operational": operational,
             "mirror_copy": ["waiting", "published"]}
    body = "waiting\nAUTOPILOT_AZURE_MIRROR=pending\nAUTOPILOT_DECISION_EVENT=" + json.dumps(event)
    response = mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=body)],
                                        structuredContent={"result": body})
    tool = "documents__decide_reconciliation" if operational else "documents__approve_reconciliation_test"
    for _ in range(2):
        await host._dispatch_decision(SimpleNamespace(config={}), tool, response)
    mirror = "mirror__publish_reconciliation_mirrors" if operational else "mirror__retry_reconciliation_test_mirror"
    publish.assert_awaited_once_with(mirror, {"run_id": "one", "language": "en"})
    expected = "published\nAUTOPILOT_AZURE_MIRROR=confirmed" if confirmed else "waiting\nAUTOPILOT_AZURE_MIRROR=pending"
    assert response.content[0].text == response.structured_content["result"] == expected
