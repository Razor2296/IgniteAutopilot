"""Ignite Autopilot desktop window (pywebview) and its bridge to the local engine.

The engine runs as its own background process so watchers and notifications keep
working when the window is closed. The bridge keeps the engine token in Python;
the page never sees it.
"""

import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

import requests
import webview

APP_DIR = Path(__file__).resolve().parent
"""The `app/` folder (backend, server, frontend)."""
sys.path.insert(0, str(APP_DIR))

from backend.core.logging_setup import configure_logging, data_dir, get_logger  # noqa: E402
from backend.core.runtime import engine_command  # noqa: E402
from backend.core.settings import get_settings  # noqa: E402

logger = get_logger("launcher")

ENGINE_START_TIMEOUT_SECONDS = 60
"""How long the window waits for a freshly started engine."""

REQUEST_TIMEOUT_SECONDS = 40
"""HTTP timeout for bridge calls (long-poll included)."""

WINDOW_SIZE = (1320, 840)
"""Initial window size."""

WINDOW_MIN_SIZE = (960, 620)
"""Smallest window size (reduced on screens that cannot hold it)."""

SCREEN_FILL = 0.9
"""Largest share of the screen the window may take when it opens, so the composer is never off-screen."""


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

    def _call(self, method: str, path: str, payload: dict | None = None, params: dict | None = None) -> Any:
        """Call the engine and return JSON, or {'error': ...} for the page to display."""
        try:
            response = self._session.request(method, engine_url(path), json=payload, params=params,
                                             headers=self._headers(), timeout=REQUEST_TIMEOUT_SECONDS)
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

    def decide(self, run_id: str, call_id: str, approved: bool) -> Any:
        """Approve or deny a pending tool call."""
        return self._call("POST", f"/api/runs/{run_id}/approvals/{call_id}", payload={"approved": bool(approved)})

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

    def pick_folder(self) -> str:
        """Open a folder picker and return the chosen path ('' when cancelled)."""
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return ""
        result = window.create_file_dialog(webview.FileDialog.FOLDER)
        return result[0] if result else ""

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


def main() -> None:
    """Start the engine (if needed) and open the window."""
    configure_logging()
    if not start_engine():
        logger.error("Opening the window without engine; the page will retry")
    bridge = DesktopBridge()
    geometry = window_geometry(*screen_size())
    logger.info("Window %sx%s at (%s, %s)", geometry["width"], geometry["height"], geometry["x"], geometry["y"])
    webview.create_window(
        "Ignite Autopilot", str(APP_DIR / "frontend" / "index.html"), js_api=bridge,
        background_color="#161717", **geometry,
    )
    webview.start(debug=os.getenv("AUTOPILOT_DEBUG") == "1")


if __name__ == "__main__":
    main()
