"""Zoom Workplace MCP server: open the client and join meetings via deep links.

Uses the installed Zoom Workplace protocol (`zoommtg://` / `zoomus://`). Joining
a meeting opens Zoom with the meeting id (and optional password); the user is
still subject to Zoom's lobby/host rules (policy: external for join with id).
"""

import os
import re
import subprocess
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from mcp_servers.shared.common import NO_WINDOW, setup_server_logging

logger = setup_server_logging("zoom")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

OWN_ACCOUNT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Opening the Zoom app on this PC (policy: auto)."""

EXTERNAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
"""Joining a meeting by id (policy: approval)."""

server = MCPServer("zoom", instructions="Zoom Workplace on this PC: open the app and join meetings via deep links.")


def _open(target: str) -> str:
    """Open an executable path or protocol URI."""
    try:
        os.startfile(target)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError:
        try:
            subprocess.Popen(["cmd", "/c", "start", "", target], close_fds=True, creationflags=NO_WINDOW)
        except OSError as exc:
            raise ToolError(f"No se pudo abrir Zoom ({target}): {exc}") from exc
    return target


def _meeting_number(raw: str) -> str:
    """Extract digits from a meeting id or zoom.us URL."""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 9:
        raise ToolError("Indica un ID de reunión de Zoom válido (solo números, 9+ dígitos).")
    return digits


@server.tool(annotations=OWN_ACCOUNT_WRITE)
async def open_app() -> str:
    """Open Zoom Workplace on this PC."""
    # Prefer the start-menu style protocol; falls back to zoom.us home.
    try:
        _open("zoommtg://zoom.us/start")
        logger.info("Opened Zoom via zoommtg protocol")
        return "Zoom abierto."
    except ToolError as exc:
        logger.warning("Zoom protocol unavailable (%s); opening the web client", exc)
        opened = _open("https://zoom.us/start/videomeeting")
        return f"Zoom abierto en el navegador ({opened})."


@server.tool(annotations=EXTERNAL)
async def join_meeting(meeting_id: str, password: str = "", display_name: str = "") -> str:
    """Join a Zoom meeting by id (optional password and display name)."""
    number = _meeting_number(meeting_id)
    # zoommtg deep link used by Zoom Workplace on Windows.
    query = ["action=join", f"confno={number}"]
    if password:
        query.append(f"pwd={quote(password)}")
    if display_name:
        query.append(f"uname={quote(display_name)}")
    uri = "zoommtg://zoom.us/join?" + "&".join(query)
    _open(uri)
    logger.info("Joining Zoom meeting %s…", number[:3])
    return f"Uniéndote a la reunión {number} en Zoom."


@server.tool(annotations=EXTERNAL)
async def join_from_url(url: str) -> str:
    """Join from a full https://zoom.us/j/... or zoommtg:// link."""
    text = url.strip()
    if text.startswith("zoommtg://") or text.startswith("zoomus://"):
        _open(text)
        return f"Abriendo {text}"
    match = re.search(r"zoom\.us/j/(\d+)", text)
    if not match:
        raise ToolError("No reconocí un enlace de reunión de Zoom en esa URL.")
    password = ""
    pwd_match = re.search(r"[?&]pwd=([^&]+)", text)
    if pwd_match:
        password = pwd_match.group(1)
    return await join_meeting(match.group(1), password=password)


@server.tool(annotations=READ)
async def how_it_works() -> str:
    """Explain what this connector can and cannot do."""
    return (
        "Zoom Workplace en este PC: Autopilot puede abrir Zoom y unirte a una reunión "
        "por ID o enlace. No crea reuniones en la nube ni gestiona grabaciones "
        "(eso requeriría una Zoom App OAuth)."
    )


if __name__ == "__main__":
    server.run()
