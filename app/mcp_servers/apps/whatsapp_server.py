"""WhatsApp Desktop MCP server: open chats and draft messages via deep links.

Uses the installed WhatsApp Desktop protocol (`whatsapp://`). Drafting a message
opens the chat with text pre-filled; the user still taps Send in WhatsApp
(policy: external). There is no unofficial scrape of chats — Cloud API would be
a separate connector if the owner adds a Meta Business account later.
"""

import os
import subprocess
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.module_config import module_value
from mcp_servers.shared.common import NO_WINDOW, setup_server_logging

logger = setup_server_logging("whatsapp")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

OWN_ACCOUNT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Opening the WhatsApp app on this PC (policy: auto)."""

EXTERNAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
"""Opening a chat with a pre-filled message (policy: approval)."""

# Shell AppsFolder id for WhatsApp Desktop (Store / sideload package family).
WHATSAPP_APPX = module_value("whatsapp_server", "whatsapp_appx")
"""UWP AppsFolder path for WhatsApp Desktop on this PC."""

server = MCPServer("whatsapp", instructions="WhatsApp Desktop on this PC: open the app and draft chats via deep links.")


def _open(target: str) -> str:
    """Open an appx shell path or protocol URI."""
    try:
        os.startfile(target)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError:
        try:
            subprocess.Popen(["cmd", "/c", "start", "", target], close_fds=True, creationflags=NO_WINDOW)
        except OSError as exc:
            raise ToolError(f"No se pudo abrir WhatsApp ({target}): {exc}") from exc
    return target


def _normalize_phone(phone: str) -> str:
    """Keep digits only (country code required, no +)."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 8:
        raise ToolError("Indica el número con código de país, solo dígitos (ej. 573001234567).")
    return digits


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def open_app() -> str:
    """Open WhatsApp Desktop on this PC."""
    opened = _open(WHATSAPP_APPX)
    logger.info("Opened WhatsApp Desktop")
    return f"WhatsApp abierto ({opened})."


@server.tool(annotations=EXTERNAL)
async def open_chat(phone: str, text: str = "") -> str:
    """Open a chat by phone (digits with country code). Optional text is pre-filled; user sends it."""
    number = _normalize_phone(phone)
    if text:
        uri = f"whatsapp://send?phone={number}&text={quote(text)}"
    else:
        uri = f"whatsapp://send?phone={number}"
    _open(uri)
    logger.info("Opened WhatsApp chat for %s…", number[:4])
    return (
        f"Chat abierto con {number}"
        + (" (mensaje listo para que lo envíes en WhatsApp)." if text else ".")
    )


@server.tool(annotations=EXTERNAL)
async def draft_message(phone: str, text: str) -> str:
    """Draft a message to a phone number in WhatsApp Desktop (does not send by itself)."""
    if not text.strip():
        raise ToolError("El mensaje no puede estar vacío.")
    return await open_chat(phone, text)


@server.tool(annotations=READ)
async def how_it_works() -> str:
    """Explain what this connector can and cannot do."""
    return (
        "WhatsApp Desktop en este PC: Autopilot puede abrir la app y dejar un chat "
        "con el texto listo. Tú pulsas Enviar. No lee el historial ni envía solo "
        "(eso requeriría WhatsApp Cloud API / Meta Business)."
    )


if __name__ == "__main__":
    server.run()
