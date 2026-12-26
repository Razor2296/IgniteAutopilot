"""IDE connector setup and isolated owner authentication."""

import json
import logging
import tomllib
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import types

from mcp_servers.shared import ide_client

logger = logging.getLogger(__name__)


def test_install_profiles_contain_only_the_launcher(tmp_path, monkeypatch):
    """All generated profiles launch the installed entry point without embedding secrets."""
    monkeypatch.setattr(ide_client, "data_dir", lambda: tmp_path)
    monkeypatch.setenv(ide_client.OWNER_ENV, "never-export")
    monkeypatch.setattr(ide_client, "module_command", lambda name: ["C:/Apps/Ignite Autopilot.exe", "--run-module", name])
    ide_client.install_profiles()
    folder = tmp_path / "mcp-clients"
    for filename, section in (("codex.toml", "mcp_servers"), ("vscode.json", "servers"), ("cursor.json", "mcpServers")):
        raw = (folder / filename).read_text(encoding="utf-8")
        spec = (tomllib.loads(raw) if filename.endswith("toml") else json.loads(raw))[section]["ignite-autopilot"]
        assert spec["command"] == "C:/Apps/Ignite Autopilot.exe"
        assert spec["args"] == ["--run-module", "mcp_servers.shared.ide_client"]
        assert "never-export" not in raw and "headers" not in raw


def test_enrollment_persists_once_per_windows_profile(monkeypatch):
    """A subsequent setup must neither prompt nor replace an existing owner credential."""
    monkeypatch.delenv(ide_client.OWNER_ENV, raising=False)
    cred = Mock(CRED_TYPE_GENERIC=1, CREDUI_FLAGS_GENERIC_CREDENTIALS=1, CREDUI_FLAGS_ALWAYS_SHOW_UI=2,
                CREDUI_FLAGS_DO_NOT_PERSIST=4, CRED_PERSIST_LOCAL_MACHINE=2)
    missing = ide_client.WindowsCredentialError(1168, "CredRead", "Element not found")
    cred.CredRead.side_effect = [missing, {"CredentialBlob": "personal".encode("utf-16-le")}]
    cred.CredUIPromptForCredentials.return_value = ("reviewer", "personal", False)
    monkeypatch.setattr(ide_client, "win32cred", cred)
    monkeypatch.setattr(ide_client, "win32api", Mock())
    published = []
    monkeypatch.setattr(ide_client, "publish_owner_token", published.append)
    ide_client.enroll()
    ide_client.enroll()
    assert published == ["personal", "personal"]
    cred.CredUIPromptForCredentials.assert_called_once()
    cred.CredWrite.assert_called_once()
    assert cred.CredWrite.call_args.args[0]["CredentialBlob"] == "personal".encode("utf-16-le")


@pytest.mark.skipif(ide_client.win32cred is None, reason="Requires Windows Credential Manager")
def test_first_install_windows_lookup_and_cancel(monkeypatch):
    """Exercise real CredRead on an absent target, then simulate closing the prompt."""
    monkeypatch.delenv(ide_client.OWNER_ENV, raising=False)
    monkeypatch.setattr(ide_client, "OWNER_TARGET", f"AutopilotTest-{uuid.uuid4()}")
    prompt = Mock(side_effect=ide_client.WindowsCredentialError(1223, "CredUIPromptForCredentials", "Cancelled"))
    monkeypatch.setattr(ide_client.win32cred, "CredUIPromptForCredentials", prompt)
    monkeypatch.setattr(ide_client, "win32api", Mock())
    ide_client.enroll()
    prompt.assert_called_once()
    ide_client.win32api.MessageBox.assert_not_called()
    assert ide_client.personal_token() == ""


def test_named_reviewer_reads_that_credential_without_logging_it(monkeypatch, caplog):
    """A named reviewer uses that alias's saved credential, and the value stays out of the log."""
    monkeypatch.delenv(ide_client.OWNER_ENV, raising=False)
    cred = Mock(CRED_TYPE_GENERIC=1)

    def read(target, _kind, _flags):
        """Return a different credential for the named reviewer than for the signed-in user."""
        blob = "razor-secret" if str(target).endswith("/razor") else "julian-secret"
        return {"CredentialBlob": blob.encode("utf-16-le")}

    cred.CredRead.side_effect = read
    monkeypatch.setattr(ide_client, "win32cred", cred)
    monkeypatch.setattr(ide_client, "OWNER_TARGET", "IgniteAutopilot/ApprovalOwner")
    with caplog.at_level(logging.INFO):
        assert ide_client.reviewer_credential("razor") == "razor-secret"
    assert "razor-secret" not in caplog.text
    cred.CredRead.side_effect = ide_client.WindowsCredentialError(1168, "CredRead", "Element not found")
    monkeypatch.setenv(ide_client.OWNER_ENV, "signed-in")
    assert ide_client.reviewer_credential("julian") == "signed-in"
    assert ide_client.reviewer_credential("not a user") == ""
    cred.CredRead.side_effect = ModuleNotFoundError("win32timezone")
    assert ide_client.reviewer_credential("razor") == "signed-in"


def test_saved_owner_token_is_published_without_being_logged(monkeypatch, caplog):
    """The installer writes the enrolled credential for the existing HTTP header and does not log it."""
    class Registry:
        """Stand-in for the Windows user-environment key."""

        def __init__(self):
            """Start with no published credential."""
            self.stored = {}

        def RegOpenKeyEx(self, root, path, reserved, access):
            """Open the stand-in environment key."""
            return self

        def RegQueryValueEx(self, key, name):
            """Return a stored value or the same missing-value error Windows uses."""
            if name not in self.stored:
                raise ide_client.WindowsCredentialError(2, "RegQueryValueEx", "not found")
            return self.stored[name], 1

        def RegSetValueEx(self, key, name, reserved, kind, value):
            """Record one environment value."""
            self.stored[name] = value

        def RegCloseKey(self, key):
            """Close the stand-in key."""

    registry = Registry()
    constants = SimpleNamespace(HKEY_CURRENT_USER=1, KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1)
    monkeypatch.setattr(ide_client, "win32api", registry)
    monkeypatch.setattr(ide_client, "win32con", constants)
    monkeypatch.setattr(ide_client, "_notify_environment", lambda: None)
    with caplog.at_level(logging.INFO):
        ide_client.publish_owner_token("")
        ide_client.publish_owner_token("personal-token")
        ide_client.publish_owner_token("personal-token")
    assert registry.stored == {ide_client.OWNER_ENV: "personal-token"}
    assert "personal-token" not in caplog.text


@pytest.mark.asyncio
async def test_only_explicit_decisions_receive_owner_header(monkeypatch):
    """Read operations never receive the owner token and missing credentials fail closed."""
    calls = []

    @asynccontextmanager
    async def remote(headers):
        """Collect a snapshot of request headers without contacting a server."""
        calls.append(dict(headers))
        yield SimpleNamespace(call_tool=call)

    async def call(name, arguments):
        """Return an empty tool response for the mocked client."""
        return types.CallToolResult(content=[])

    monkeypatch.setattr(ide_client, "remote", remote)
    monkeypatch.setattr(ide_client, "Server", lambda name, **kwargs: SimpleNamespace(**kwargs))
    server = ide_client.ide_server({"X-Autopilot-Token": "engine"})
    decision = types.CallToolRequestParams(name="decide_task", arguments={"approved": False})
    for token in ("", "engine"):
        monkeypatch.setattr(ide_client, "personal_token", lambda token=token: token)
        assert (await server.on_call_tool(None, decision)).is_error
    assert not calls
    monkeypatch.setattr(ide_client, "personal_token", lambda: "personal")
    await server.on_call_tool(None, decision)
    await server.on_call_tool(None, types.CallToolRequestParams(name="get_task"))
    assert calls == [{"X-Autopilot-Token": "engine", "X-Autopilot-Owner-Token": "personal"},
                     {"X-Autopilot-Token": "engine"}]


@pytest.mark.asyncio
async def test_named_reviewer_decision_uses_that_saved_credential(monkeypatch):
    """decide_task with reviewer= selects that alias's credential for the owner header."""
    calls = []

    @asynccontextmanager
    async def remote(headers):
        """Collect a snapshot of request headers without contacting a server."""
        calls.append(dict(headers))
        yield SimpleNamespace(call_tool=call)

    async def call(name, arguments):
        """Return an empty tool response for the mocked client."""
        return types.CallToolResult(content=[])

    monkeypatch.setattr(ide_client, "remote", remote)
    monkeypatch.setattr(ide_client, "Server", lambda name, **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(ide_client, "reviewer_credential",
                        lambda alias: "razor-secret" if alias == "razor" else "")
    monkeypatch.setattr(ide_client, "personal_token", lambda: "julian-secret")
    monkeypatch.setattr(ide_client, "owner_identity",
                        lambda _headers, _engine: "razor")
    server = ide_client.ide_server({"X-Autopilot-Token": "engine"})
    named = types.CallToolRequestParams(
        name="decide_task",
        arguments={"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor"},
    )
    assert not (await server.on_call_tool(None, named)).is_error
    assert calls == [{"X-Autopilot-Token": "engine", "X-Autopilot-Owner-Token": "razor-secret"}]


@pytest.mark.asyncio
async def test_named_reviewer_decision_rejects_a_different_saved_credential(monkeypatch):
    """A named reviewer cannot present another person's saved credential to APIM."""
    calls = []

    @asynccontextmanager
    async def remote(headers):
        """Collect a snapshot of request headers without contacting a server."""
        calls.append(dict(headers))
        yield SimpleNamespace(call_tool=call)

    async def call(name, arguments):
        """Return an empty tool response for the mocked client."""
        return types.CallToolResult(content=[])

    monkeypatch.setattr(ide_client, "remote", remote)
    monkeypatch.setattr(ide_client, "Server", lambda name, **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(ide_client, "reviewer_credential", lambda _alias: "julian-secret")
    monkeypatch.setattr(ide_client, "owner_identity", lambda _headers, _engine: "julian")
    server = ide_client.ide_server({"X-Autopilot-Token": "engine"})
    named = types.CallToolRequestParams(
        name="decide_task",
        arguments={"run_id": "proposal_x", "call_id": "call_x", "approved": True, "reviewer": "razor"},
    )
    assert (await server.on_call_tool(None, named)).is_error
    assert not calls
