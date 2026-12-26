"""Installed stdio client for the Autopilot agent behind APIM."""

import asyncio
import ctypes
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.paths import data_dir
from backend.core.runtime import module_command
from backend.core.settings import get_secret, get_settings
from backend.tools.mcp_gateway import OWNER_HEADER, error_result, owner_identity

try:
    import win32api
    import win32con
    import win32cred
    import win32timezone
    from pywintypes import error as WindowsCredentialError
except ImportError:
    win32api = win32con = win32cred = win32timezone = None
    WindowsCredentialError = OSError

logger = get_logger("ide_client")

OWNER_ENV = "AUTOPILOT_OWNER_TOKEN"
"""Name of the credential the existing HTTP owner header already reads. The installer publishes it."""

AUTH_ENV = "AUTOPILOT_MCP_AUTH"
"""Optional agent credential injected into the client process."""

CLOUD_ENV = "AUTOPILOT_CLOUD_TOKEN"
"""Engine secret name in the existing vault registry."""

APIM_ENV = "AUTOPILOT_APIM_AUTOPILOT_KEY"
"""Gateway subscription credential name."""

OWNER_TARGET = module_value("ide_client", "owner_target")
"""Generic credential scoped to the signed-in Windows user."""

CREDENTIAL_TIMEZONE = win32timezone
"""pywin32 imports this module only while decoding a saved credential timestamp."""

AGENT_URL = module_value("ide_client", "agent_url")
"""APIM route for agent tools only."""


def personal_token() -> str:
    """Resolve an injected credential or the current Windows user's saved credential."""
    injected = os.getenv(OWNER_ENV, "").strip()
    if injected or win32cred is None:
        return injected
    return _read_credential(OWNER_TARGET)


def reviewer_credential(alias: str) -> str:
    """Return the saved credential for one enrolled alias. Never log the value.

    A named reviewer is read from that alias's own credential first. The signed-in credential is
    returned only when no separate one exists, so the caller can reject a different person.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", alias):
        return ""
    specific = _read_credential(f"{OWNER_TARGET}/{alias}")
    return specific or personal_token()


def _read_credential(target: str) -> str:
    """Read one generic credential. Missing or unreadable entries become an empty value."""
    if win32cred is None or CREDENTIAL_TIMEZONE is None:
        return ""
    try:
        saved = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        return saved["CredentialBlob"].decode("utf-16-le").strip()
    except (WindowsCredentialError, UnicodeError, KeyError, AttributeError, ImportError):
        logger.info("No usable approval credential for the requested reviewer")
        return ""


def publish_owner_token(token: str) -> None:
    """Publish an enrolled credential for the existing HTTP owner header. Never log the value."""
    if not token or win32api is None or win32con is None:
        return
    key = None
    try:
        key = win32api.RegOpenKeyEx(win32con.HKEY_CURRENT_USER, "Environment", 0,
                                    win32con.KEY_QUERY_VALUE | win32con.KEY_SET_VALUE)
        try:
            current, _ = win32api.RegQueryValueEx(key, OWNER_ENV)
        except WindowsCredentialError as exc:
            if getattr(exc, "winerror", None) != 2:
                raise
            logger.info("Owner credential was not yet published for the HTTP approval header")
            current = ""
        if current == token:
            return
        win32api.RegSetValueEx(key, OWNER_ENV, 0, win32con.REG_SZ, token)
    except (OSError, WindowsCredentialError):
        logger.warning("Owner credential could not be published for the HTTP approval header")
        return
    finally:
        if key is not None:
            try:
                win32api.RegCloseKey(key)
            except (OSError, WindowsCredentialError):
                logger.info("Owner credential registry key was already closed")
    _notify_environment()
    logger.info("Owner credential published for the HTTP approval header")


def _notify_environment() -> None:
    """Tell Windows that the user environment changed, without naming the credential."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    except (AttributeError, OSError):
        logger.info("Owner credential is saved and applies to new processes")


def enroll(replace: bool = False) -> None:
    """Save the owner credential and publish it for the existing HTTP header.

    An existing credential is not prompted again. The value never comes from the command line.
    """
    if win32cred is None:
        return
    current = "" if replace else personal_token()
    if current:
        publish_owner_token(current)
        return
    try:
        flags = (win32cred.CREDUI_FLAGS_GENERIC_CREDENTIALS | win32cred.CREDUI_FLAGS_ALWAYS_SHOW_UI
                 | win32cred.CREDUI_FLAGS_DO_NOT_PERSIST)
        name, token, _ = win32cred.CredUIPromptForCredentials(
            TargetName=OWNER_TARGET, AuthError=0, Flags=flags, Save=False,
            UiInfo={"CaptionText": "Autopilot MCP", "MessageText": tr("ide_owner_setup")},
        )
        token = token.strip()
        if not token or not token.isascii() or not token.isprintable():
            raise ValueError("Invalid credential format")
        win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": OWNER_TARGET,
                             "UserName": name, "CredentialBlob": token.encode("utf-16-le"),
                             "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        publish_owner_token(token)
        win32api.MessageBox(0, tr("ide_owner_saved"), "Autopilot MCP", 0)
    except (WindowsCredentialError, ValueError) as exc:
        if getattr(exc, "winerror", None) == 1223:
            logger.info("Owner enrollment cancelled")
            return
        logger.warning("Owner enrollment unavailable (%s)", type(exc).__name__)
        win32api.MessageBox(0, tr("ide_owner_error"), "Autopilot MCP", 0)


@asynccontextmanager
async def remote(headers: dict[str, str]):
    """Keep credentials on the trusted APIM origin and keep owner sessions separate.

    Raises:
        RuntimeError: The configured gateway is not the trusted agent route.
    """
    if AGENT_URL != "https://ignite-autopilot-apim.azure-api.net/autopilot/mcp/agent":
        raise RuntimeError("Invalid agent endpoint")
    async with httpx2.AsyncClient(headers=headers, follow_redirects=False,
                                 timeout=module_value("mcp_host", "tool_call_timeout_seconds")) as client:
        async with streamable_http_client(AGENT_URL, http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


def ide_server(headers: dict[str, str]) -> Server:
    """Forward agent tools without distributing the owner's credential to IDEs."""
    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        """Discover the deployed toolset using only service credentials."""
        async with remote(headers) as session:
            return await session.list_tools()

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        """Use a private owner header for one explicit decision. Never retry a write."""
        request_headers = headers.copy()
        arguments = dict(params.arguments or {})
        if params.name == "decide_task":
            reviewer = str(arguments.get("reviewer") or "").strip()
            token = reviewer_credential(reviewer) if reviewer else personal_token()
            if not token or token == headers["X-Autopilot-Token"]:
                return error_result(tr("ide_owner_missing"))
            if reviewer:
                alias = await asyncio.to_thread(
                    owner_identity, [(OWNER_HEADER, token.encode())], headers["X-Autopilot-Token"])
                if alias.lower() != reviewer.lower():
                    logger.info("Named reviewer does not match the saved approval credential")
                    return error_result(tr("reviewer_unverified", reviewer=reviewer))
            request_headers["X-Autopilot-Owner-Token"] = token
        try:
            async with remote(request_headers) as session:
                return await session.call_tool(params.name, arguments)
        except Exception as exc:
            logger.warning("MCP request unconfirmed (%s)", type(exc).__name__)
            return error_result(tr("ide_connection_error"))

    return Server("ignite-autopilot", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve() -> None:
    """Run the installed client over the IDE's private stdio pipes.

    Raises:
        RuntimeError: Service authentication is unavailable.
    """
    publish_owner_token(personal_token())
    get_settings()
    headers = {"X-Autopilot-Token": os.getenv(AUTH_ENV) or get_secret(CLOUD_ENV),
               "Ocp-Apim-Subscription-Key": get_secret(APIM_ENV)}
    if not all(headers.values()):
        raise RuntimeError("Autopilot APIM credentials unavailable")
    server = ide_server(headers)
    async with stdio_server() as streams:
        await server.run(streams[0], streams[1], server.create_initialization_options())


def install_profiles() -> None:
    """Write importable IDE settings for the actual installation path, without credentials.

    Raises:
        OSError: The user's client settings folder could not be written.
    """
    folder = data_dir() / "mcp-clients"
    folder.mkdir(parents=True, exist_ok=True)
    executable, *args = module_command("mcp_servers.shared.ide_client")
    spec = {"command": executable, "args": args}
    for filename, key in (("cursor.json", "mcpServers"), ("vscode.json", "servers")):
        profile = {"ignite-autopilot": {**spec, "type": "stdio"} if key == "servers" else spec}
        (folder / filename).write_text(json.dumps({key: profile}, indent=2), encoding="utf-8")
    (folder / "codex.toml").write_text(
        "[mcp_servers.ignite-autopilot]\n" + f"command = {json.dumps(executable, ensure_ascii=False)}\n"
        + f"args = {json.dumps(args)}\nstartup_timeout_sec = 120\ntool_timeout_sec = 900\n", encoding="utf-8",
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        install_profiles()
        publish_owner_token(personal_token())
    elif sys.argv[1:] in (["--enroll"], ["--replace"]):
        enroll(replace=sys.argv[1] == "--replace")
    else:
        asyncio.run(serve())
