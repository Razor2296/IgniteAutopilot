"""Ignite Autopilot desktop window (pywebview) and its bridge to the local engine.

The engine runs as its own background process so watchers and notifications keep
working when the window is closed. The bridge keeps the engine token in Python;
the page never sees it.
"""

import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

import requests
import webview
from webview.dom import DOMEventHandler

try:
    import pywintypes
    import win32clipboard
    import win32con
except ImportError:  # pywin32 is Windows-only; pasting files from Explorer then falls back to bytes
    pywintypes = win32clipboard = win32con = None

APP_DIR = Path(__file__).resolve().parents[1]
"""The `app/` folder (backend, server, frontend); `_internal` inside the installed exe."""
sys.path.insert(0, str(APP_DIR))

from backend.core.logging_setup import configure_logging, get_logger  # noqa: E402
from backend.core.module_config import module_value  # noqa: E402
from backend.core.paths import data_dir  # noqa: E402
from backend.core.runtime import engine_command  # noqa: E402
from backend.core.settings import get_settings  # noqa: E402

DEBUG_ENV = "AUTOPILOT_DEBUG"
"""Env var that opens the window with the web inspector when set to 1."""

logger = get_logger("launcher")

ENGINE_START_TIMEOUT_SECONDS = module_value("launcher", "engine_start_timeout_seconds")
"""How long the window waits for a freshly started engine."""

REQUEST_TIMEOUT_SECONDS = module_value("launcher", "request_timeout_seconds")
"""HTTP timeout for bridge calls (long-poll included)."""

WINDOW_SIZE = tuple(module_value("launcher", "window_size"))
"""Initial window size."""

WINDOW_MIN_SIZE = tuple(module_value("launcher", "window_min_size"))
"""Smallest window size (reduced on screens that cannot hold it)."""

SCREEN_FILL = module_value("launcher", "screen_fill")
"""Largest share of the screen the window may take when it opens, so the composer is never off-screen."""

MAX_ATTACH_PATHS = module_value("launcher", "max_attach_paths")
"""Most paths attached in one pick, drop or paste (same cap as the engine)."""

ENGINE_STOP_TIMEOUT_SECONDS = module_value("launcher", "engine_stop_timeout_seconds")
"""How long a restart waits for the old engine to stop answering before starting a new one."""

SETUP_CHECK_TIMEOUT_SECONDS = module_value("launcher", "setup_check_timeout_seconds")
"""HTTP timeout of a full setup diagnosis (several `az` calls)."""


def window_geometry(screen_width: int, screen_height: int) -> dict[str, Any]:
    """Size and centered position that fit the screen (default size when it fits)."""
    width = min(WINDOW_SIZE[0], int(screen_width * SCREEN_FILL))
    height = min(WINDOW_SIZE[1], int(screen_height * SCREEN_FILL))
    return {
        "width": width, "height": height,
        "x": max(0, (screen_width - width) // 2), "y": max(0, (screen_height - height) // 2),
        "min_size": (min(WINDOW_MIN_SIZE[0], width), min(WINDOW_MIN_SIZE[1], height)),
    }


def screen_size() -> tuple[int, int]:
    """Primary screen size in window units (the default window size when it cannot be read)."""
    try:
        screen = webview.screens[0]
        return int(screen.width), int(screen.height)
    except (IndexError, AttributeError, OSError) as exc:
        logger.warning("Screen size unavailable (%s); using the default window size", exc)
        return WINDOW_SIZE[0] * 2, WINDOW_SIZE[1] * 2


def engine_url(path: str) -> str:
    """Return the full URL of an engine endpoint."""
    settings = get_settings()
    return f"http://{settings.host}:{settings.port}{path}"


def engine_alive() -> bool:
    """True when the engine answers /health."""
    try:
        return requests.get(engine_url("/health"), timeout=2).ok
    except requests.RequestException as exc:
        logger.debug("Engine not answering /health yet: %s", exc)
        return False


def start_engine() -> bool:
    """Start the engine detached (no console) and wait until it is healthy."""
    if engine_alive():
        return True
    command = engine_command()
    flags = 0x00000008 | 0x00000200 | 0x08000000 if os.name == "nt" else 0  # DETACHED | NEW_GROUP | NO_WINDOW
    try:
        subprocess.Popen(command, cwd=APP_DIR, creationflags=flags, close_fds=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError as exc:
        logger.error("Engine could not start: %s", exc)
        return False
    deadline = time.monotonic() + ENGINE_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if engine_alive():
            logger.info("Engine started")
            return True
        time.sleep(0.5)
    logger.error("Engine did not become healthy in %ss", ENGINE_START_TIMEOUT_SECONDS)
    return False


class DesktopBridge:
    """Methods exposed to the page as `window.pywebview.api.*`."""

    def __init__(self) -> None:
        """Prepare the HTTP session; the token is read lazily."""
        self._session = requests.Session()
        self._token = ""

    def _headers(self) -> dict[str, str]:
        """Return the auth header, reading the token file when needed."""
        if not self._token:
            try:
                self._token = (data_dir() / "engine_token").read_text(encoding="utf-8").strip()
            except OSError as exc:
                logger.error("Engine token unreadable: %s", exc)
        return {"X-Autopilot-Token": self._token}

    def _call(self, method: str, path: str, payload: dict | None = None, params: dict | None = None,
              timeout: int = REQUEST_TIMEOUT_SECONDS) -> Any:
        """Call the engine and return JSON, or {'error': ...} for the page to display."""
        try:
            response = self._session.request(method, engine_url(path), json=payload, params=params,
                                             headers=self._headers(), timeout=timeout)
        except requests.RequestException as exc:
            logger.warning("Engine call %s %s failed: %s", method, path, exc)
            return {"error": "El motor de Autopilot no responde. Reintentando…", "offline": True}
        if response.status_code == 401:
            self._token = ""
        if not response.ok:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                logger.debug("Engine error body is not JSON (%s)", response.status_code)
                detail = response.text
            return {"error": str(detail)[:300], "status": response.status_code}
        return response.json()

    def status(self) -> Any:
        """Return engine status (servers, watchers, profile)."""
        return self._call("GET", "/api/status")

    def threads(self) -> Any:
        """Return the thread list."""
        return self._call("GET", "/api/threads")

    def thread(self, thread_id: str) -> Any:
        """Return one thread's transcript."""
        return self._call("GET", f"/api/threads/{thread_id}")

    def delete_thread(self, thread_id: str) -> Any:
        """Delete a thread."""
        return self._call("DELETE", f"/api/threads/{thread_id}")

    def start_run(self, payload: dict) -> Any:
        """Start a run from the composer payload."""
        return self._call("POST", "/api/runs", payload=payload)

    def events(self, run_id: str, after: int) -> Any:
        """Long-poll run events."""
        return self._call("GET", f"/api/runs/{run_id}/events", params={"after": int(after)})

    def pending_reconciliations(self) -> Any:
        """Read saved decisions even after the original conversation ends."""
        return self._call("GET", "/api/reconciliations/pending")

    def decide(self, run_id: str, call_id: str, approved: bool, reason: str = "") -> Any:
        """Approve or deny a pending tool call."""
        # A saved proposal verifies the workbook and waits for publication before replying.
        timeout = module_value("mcp_host", "tool_call_timeout_seconds") if run_id.startswith("proposal_") else REQUEST_TIMEOUT_SECONDS
        return self._call("POST", f"/api/runs/{run_id}/approvals/{call_id}", payload={"approved": bool(approved), "reason": reason}, timeout=timeout)

    def cancel(self, run_id: str) -> Any:
        """Cancel a run."""
        return self._call("POST", f"/api/runs/{run_id}/cancel")

    def transcribe(self, audio_base64: str, mime_type: str) -> Any:
        """Send a voice note to the engine and return {'text': ...} or {'error': ...}."""
        return self._call("POST", "/api/transcribe", payload={"audio_base64": audio_base64, "mime_type": mime_type})

    def voice_note(self, voice_id: str) -> Any:
        """Return a stored voice note {'audio_base64', 'mime_type'} for the chat history player."""
        return self._call("GET", f"/api/voice/{voice_id}")

    def activity(self) -> Any:
        """Return the activity log."""
        return self._call("GET", "/api/activity", params={"limit": 100})

    def ensure_engine(self) -> bool:
        """Start the engine if it stopped (called by the page when offline)."""
        return start_engine()

    def set_language(self, language: str) -> Any:
        """Change the language (window, engine messages, agent replies); returns the updated profile."""
        return self._call("POST", "/api/language", payload={"language": str(language or "")})

    def setup_status(self, full: bool = False) -> Any:
        """Return the first-run setup report (model keys, Azure CLI, sign-in, Key Vault)."""
        return self._call("GET", "/api/setup", params={"full": "true" if full else "false"}, timeout=SETUP_CHECK_TIMEOUT_SECONDS)

    def setup_login(self) -> Any:
        """Start the Azure sign-in in the browser."""
        return self._call("POST", "/api/setup/login")

    def setup_install_cli(self) -> Any:
        """Start the Azure CLI install (Windows asks for elevation)."""
        return self._call("POST", "/api/setup/install-cli")

    def restart_engine(self) -> bool:
        """Restart the engine so it loads the newly available keys; True when the new one is healthy."""
        result = self._call("POST", "/api/setup/restart")
        if isinstance(result, dict) and result.get("error"):
            logger.warning("Engine restart refused: %s", result["error"])
            return False
        deadline = time.monotonic() + ENGINE_STOP_TIMEOUT_SECONDS
        while time.monotonic() < deadline and engine_alive():
            time.sleep(0.5)
        self._token = ""
        return start_engine()

    def pick_folder(self) -> str:
        """Open a folder picker and return the chosen path ('' when cancelled)."""
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return ""
        result = window.create_file_dialog(webview.FileDialog.FOLDER)
        return result[0] if result else ""

    def attach_paths(self, paths: list) -> Any:
        """Attach existing files or folders (grants the MCP servers access) and return their chip records."""
        clean = [str(path) for path in paths or [] if str(path).strip()][:MAX_ATTACH_PATHS]
        if not clean:
            return {"attachments": []}
        return self._call("POST", "/api/attachments", payload={"paths": clean})

    def pick_files(self) -> Any:
        """Open a multi-file picker and attach the chosen files."""
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return {"attachments": []}
        result = window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True)
        return self.attach_paths(list(result or []))

    def pick_attachment_folder(self) -> Any:
        """Open a folder picker and attach the chosen folder."""
        path = self.pick_folder()
        return self.attach_paths([path]) if path else {"attachments": []}

    def upload_file(self, name: str, data_base64: str) -> Any:
        """Store pasted or dropped bytes that have no disk path and return the chip record."""
        return self._call("POST", "/api/uploads", payload={"name": str(name or "archivo"), "data_base64": str(data_base64 or "")})

    def clipboard_paths(self) -> list[str]:
        """Return the files or folders copied in Explorer (CF_HDROP), [] when the clipboard holds none."""
        if win32clipboard is None:
            return []
        try:
            win32clipboard.OpenClipboard()
            try:
                if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP):
                    return []
                return [str(path) for path in win32clipboard.GetClipboardData(win32con.CF_HDROP)][:MAX_ATTACH_PATHS]
            finally:
                win32clipboard.CloseClipboard()
        except pywintypes.error as exc:
            logger.warning("Clipboard unreadable: %s", exc)
            return []

    def open_external(self, url: str) -> bool:
        """Open an http(s) link in the default browser."""
        if not str(url).lower().startswith(("http://", "https://")):
            logger.warning("Blocked non-http link: %s", str(url)[:80])
            return False
        try:
            return webbrowser.open(url)
        except webbrowser.Error as exc:
            logger.error("Browser could not open %s: %s", url[:80], exc)
            return False


def dropped_items(event: dict) -> list[dict[str, str]]:
    """Return name and real path of each file or folder in a native drop event ('' path when it has none)."""
    files = (event.get("dataTransfer") or {}).get("files") or []
    return [{"name": str(item.get("name", "")), "path": str(item.get("pywebviewFullPath", ""))} for item in files][:MAX_ATTACH_PATHS]


def bind_native_drop(window: webview.Window) -> None:
    """Register a DOM drop handler so pywebview reports real paths of dropped files and folders to the page."""

    def on_drop(event: dict) -> None:
        """Forward the dropped items to the page, which attaches them (or uploads the ones without a path)."""
        window.evaluate_js(f"window.autopilotNativeDrop && window.autopilotNativeDrop({json.dumps(dropped_items(event))})")

    window.dom.document.events.drop += DOMEventHandler(on_drop, True, False)
    logger.info("Native drag and drop enabled")


def main() -> None:
    """Start the engine (if needed) and open the window."""
    configure_logging()
    if not start_engine():
        logger.error("Opening the window without engine; the page will retry")
    bridge = DesktopBridge()
    geometry = window_geometry(*screen_size())
    logger.info("Window %sx%s at (%s, %s)", geometry["width"], geometry["height"], geometry["x"], geometry["y"])
    window = webview.create_window(
        "Ignite Autopilot", str(APP_DIR / "frontend" / "index.html"), js_api=bridge,
        background_color="#161717", **geometry,
    )
    window.events.loaded += bind_native_drop
    webview.start(debug=os.getenv(DEBUG_ENV) == "1")


if __name__ == "__main__":
    main()
