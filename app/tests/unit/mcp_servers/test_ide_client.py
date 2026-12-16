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


def test_saved_owner_token_is_published_without_being_logged(monkeypatch, caplog):
    """The installer writes the enrolled credential for the existing HTTP header and does not log it."""
    class Registry:
        """Stand-in for the Windows user-environment key."""

        REG_SZ = 1
        HKEY_CURRENT_USER = 1
        KEY_SET_VALUE = 2
        KEY_QUERY_VALUE = 1

        def __init__(self):
            """Start with no published credential."""
            self.stored = {}

        def OpenKey(self, root, path, reserved, access):
            """Return this registry so the caller can read and write one value."""
            return self

        def __enter__(self):
            """Support the registry key context manager."""
            return self

        def __exit__(self, *args):
            """Close the stand-in key."""
            return False

        def QueryValueEx(self, key, name):
            """Return a stored value or the same error Windows uses for a missing one."""
            if name not in self.stored:
                raise FileNotFoundError(name)
            return self.stored[name], self.REG_SZ

        def SetValueEx(self, key, name, reserved, kind, value):
            """Record one environment value."""
            self.stored[name] = value

    registry = Registry()
    monkeypatch.setattr(ide_client, "winreg", registry)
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
