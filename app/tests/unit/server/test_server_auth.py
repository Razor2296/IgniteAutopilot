"""Engine HTTP security: fail-closed token auth, health without data, id validation."""

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.processors.runs import RunStore, ThreadStore
from server import main as server

logger = logging.getLogger(__name__)


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with the real routes but no lifespan (no MCP servers, no watchers)."""

    @asynccontextmanager
    async def no_lifespan(_app):
        """Skip engine startup."""
        yield

    monkeypatch.setattr(server.app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(server.engine, "token", "t" * 43)
    monkeypatch.setattr(server.engine, "runs", RunStore(), raising=False)
    monkeypatch.setattr(server.engine, "threads", ThreadStore(tmp_path / "threads"), raising=False)
    with TestClient(server.app) as test_client:
        yield test_client


def test_health_is_public_and_minimal(client):
    """/health answers without a token and exposes no data."""
    response = client.get("/health")
    assert response.status_code == 200 and set(response.json()) == {"ok", "version"}


@pytest.mark.parametrize("token", ["", "wrong", "t" * 42])
def test_api_rejects_missing_or_wrong_token(client, token):
    """Every /api route fails closed without the exact token."""
    assert client.get("/api/threads", headers={"X-Autopilot-Token": token}).status_code == 401


def test_api_accepts_the_token(client):
    """The right token reaches the route."""
    assert client.get("/api/threads", headers={"X-Autopilot-Token": "t" * 43}).status_code == 200


def test_hosted_decision_needs_an_independent_owner(client, monkeypatch):
    """The generic REST route cannot bypass the hosted owner check."""
    monkeypatch.setattr(server.engine, "gateway", object())
    url = "/api/runs/run_123456/approvals/call_123456"
    headers = {"X-Autopilot-Token": "t" * 43}
    assert client.post(url, headers=headers, json={"approved": True}).status_code == 403
    headers["X-Autopilot-Owner-Token"] = headers["X-Autopilot-Token"]
    assert client.post(url, headers=headers, json={"approved": False}).status_code == 403
    assert client.post(url, headers=headers, json={"approved": "yes"}).status_code == 422


def test_empty_engine_token_rejects_everything(client, monkeypatch):
    """If the engine has no token yet, nothing is accepted (not even an empty header)."""
    monkeypatch.setattr(server.engine, "token", "")
    assert client.get("/api/threads", headers={"X-Autopilot-Token": ""}).status_code == 401


def test_unsafe_thread_ids_are_rejected(client):
    """Path-like ids return 400/404, never touch the file system."""
    headers = {"X-Autopilot-Token": "t" * 43}
    assert client.get("/api/threads/..%2F..%2Fetc", headers=headers).status_code in (400, 404)
    assert client.get("/api/runs/bad id/events", headers=headers).status_code in (400, 404)


def test_token_file_is_random_and_reused(tmp_path):
    """The engine token is 256-bit random and stable across restarts."""
    first = server.load_or_create_token()
    assert len(first) >= 43
    assert server.load_or_create_token() == first


def test_registered_pending_route_keeps_engine_authentication(client, monkeypatch):
    """Protect process routes with the same token as the shared API."""
    host = SimpleNamespace(call=AsyncMock(return_value=("[]", False)))
    monkeypatch.setattr(server.engine, "host", host, raising=False)
    route = "/api/reconciliations/pending"
    assert client.get(route).status_code == 401
    host.call.assert_not_awaited()
    response = client.get(route, headers={"X-Autopilot-Token": "t" * 43})
    assert response.status_code == 200 and response.json() == {"proposals": []}
    host.call.assert_awaited_once_with("documents__reconciliation_status", {"pending_only": True, "limit": 20})


def test_repeated_desktop_start_returns_original_run(client, monkeypatch):
    """A lost response can be retried with the same ID but never with different input."""
    runner = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(server.engine, "runner", runner, raising=False)
    monkeypatch.setattr(server.engine, "tasks", set(), raising=False)
    headers = {"X-Autopilot-Token": "t" * 43}
    body = {"text": "One action", "request_id": "a" * 32}
    first = client.post("/api/runs", json=body, headers=headers)
    assert first.status_code == 200
    retry = client.post("/api/runs", json=body, headers=headers)
    assert retry.json() == first.json()
    conflict = client.post("/api/runs", json={**body, "text": "Another action"}, headers=headers)
    assert conflict.status_code == 409
    assert runner.execute.call_count == 1
