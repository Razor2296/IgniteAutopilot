"""Composer attachments in the window: attach menu, chips, drag and drop with real paths, paste, send payload."""

import logging
import re
from pathlib import Path

from desktop import launcher

logger = logging.getLogger(__name__)

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
"""The window's static files."""

INDEX = (FRONTEND / "index.html").read_text(encoding="utf-8")
"""Window markup."""

APP_JS = (FRONTEND / "js" / "app.js").read_text(encoding="utf-8")
"""Window logic."""

CSS = (FRONTEND / "css" / "app.css").read_text(encoding="utf-8")
"""Window styles."""


def body_of(name: str) -> str:
    """Return the source of one app.js function (up to the next top-level function)."""
    return APP_JS.split(f"function {name}(", 1)[1].split("\n    function ", 1)[0]


def test_attach_menu_offers_files_and_folder():
    """The + button opens a menu with Archivos and Carpeta, plus the drag/paste hint."""
    assert 'id="attach-menu"' in INDEX and 'data-attach="files"' in INDEX and 'data-attach="folder"' in INDEX
    assert "Ctrl+V" in INDEX and 'id="attachments"' in INDEX and 'id="drop-overlay"' in INDEX
    wiring = body_of("wireAttachments")
    assert "pick_attachment_folder" in wiring and "pick_files" in wiring


def test_chips_never_inject_file_names_as_html():
    """File names come from disk or the clipboard, so chips set them with textContent."""
    chip = body_of("attachmentChip")
    assert "name.textContent" in chip and "meta.textContent" in chip
    assert "item.name}" not in chip and "innerHTML" not in chip


def test_drop_uses_native_paths_and_uploads_only_pathless_files():
    """Dropped items with a real path are attached as-is; only files without one are uploaded."""
    assert "window.autopilotNativeDrop" in APP_JS
    native = APP_JS.split("window.autopilotNativeDrop = (items) => {", 1)[1].split("};", 1)[0]
    assert "attach_paths" in native and "uploadFiles" in native and "state.dropHandled = true" in native
    wiring = body_of("wireAttachments")
    assert "addEventListener('drop'" in wiring and "NATIVE_DROP_WAIT_MS" in wiring


def test_paste_prefers_explorer_paths_then_uploads_images():
    """Ctrl+V asks the bridge for copied Explorer paths first; screenshots are uploaded with a readable name."""
    wiring = body_of("wireAttachments")
    paste = wiring.split("addEventListener('paste'", 1)[1]
    assert paste.index("clipboard_paths") < paste.index("uploadFiles") and "pastedName" in paste


def test_send_carries_attachments_and_restores_them_on_error():
    """The run payload includes the chips; a failed start puts them back in the composer."""
    send = body_of("send")
    assert re.search(r"attachments,\s*\};", send) and "t('attach_default_text')" in send
    assert "api('start_run', { ...payload, request_id: draft.submission.id })" in send
    assert "state.attachments = attachments;" in send
    assert "has-content', !!input.value.trim() || state.attachments.length" in APP_JS


def test_history_shows_attachment_chips():
    """Reopened chats render the chips stored in the transcript."""
    assert "attachments: item.attachments" in body_of("renderTranscript")
    assert ".bubble-attachments" in CSS and ".att-chip" in CSS and ".drop-overlay" in CSS


def test_native_drop_items_keep_real_paths():
    """The pywebview drop event yields name + real path (empty for browser-dragged images)."""
    event = {"dataTransfer": {"files": [
        {"name": "contrato.pdf", "pywebviewFullPath": "C:\\Users\\j\\Desktop\\contrato.pdf"},
        {"name": "web.png"},
    ]}}
    assert launcher.dropped_items(event) == [
        {"name": "contrato.pdf", "path": "C:\\Users\\j\\Desktop\\contrato.pdf"}, {"name": "web.png", "path": ""},
    ]
    assert launcher.dropped_items({}) == []


def test_bridge_attach_paths_caps_and_skips_empty(monkeypatch):
    """The bridge drops blanks, caps the list and posts it to /api/attachments."""
    calls = []
    bridge = launcher.DesktopBridge()
    monkeypatch.setattr(bridge, "_call", lambda method, path, payload=None, params=None: calls.append((method, path, payload)) or {"attachments": []})
    assert bridge.attach_paths([]) == {"attachments": []} and not calls
    bridge.attach_paths(["", *[f"C:/f{i}.txt" for i in range(60)]])
    assert calls[0][:2] == ("POST", "/api/attachments") and len(calls[0][2]["paths"]) == launcher.MAX_ATTACH_PATHS


def test_clipboard_paths_without_pywin32_is_empty(monkeypatch):
    """Without pywin32 the paste falls back to uploading bytes."""
    monkeypatch.setattr(launcher, "win32clipboard", None)
    assert launcher.DesktopBridge().clipboard_paths() == []
