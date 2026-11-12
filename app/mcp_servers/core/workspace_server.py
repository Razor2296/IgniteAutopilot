"""Workspace MCP server (Codex-style): browse, read, search, edit and run commands in the user's folders.

Every path is confined to `AUTOPILOT_WORKSPACE_ROOTS`. Writes keep a backup of the
previous version in `<data>/backups`, which makes them reversible (policy: auto).
Commands are destructive (policy: approval unless "Approve for me").
"""

import fnmatch
import os
import re
import subprocess
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.core.tuning import tuning
from mcp_servers.shared.common import NO_WINDOW, backup_file, configured_roots, confine, setup_server_logging, workspace_roots

logger = setup_server_logging("workspace")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

REVERSIBLE_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Annotation of writes that keep a backup."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Annotation of tools whose effects cannot be undone automatically."""

MAX_READ_LINES = tuning("workspace_server", "max_read_lines")
"""Upper bound of lines returned by one read_file call."""

MAX_FILE_BYTES = tuning("workspace_server", "max_file_bytes")
"""Files larger than this are not read or searched."""

MAX_SEARCH_RESULTS = tuning("workspace_server", "max_search_results")
"""Upper bound of matches returned by search_text."""

COMMAND_TIMEOUT_SECONDS = tuning("workspace_server", "command_timeout_seconds")
"""Upper bound of one run_command call."""

COMMAND_OUTPUT_CHARS = tuning("workspace_server", "command_output_chars")
"""Command output is truncated to this many characters."""

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache"}
"""Folders skipped by listing depth > 1 and by search."""

server = MCPServer("workspace", instructions="Files and commands in the user's workspace folders (Codex-style).")


def _backup(path: Path) -> str:
    """Copy the current file to the backups folder and return the backup path ('' when new)."""
    return backup_file(path)


@server.tool(annotations=READ)
def list_roots() -> str:
    """List the folders Autopilot is allowed to read and edit."""
    return "\n".join(str(root) for root in workspace_roots()) or "(no workspace roots configured)"


@server.tool(annotations=READ)
def list_dir(path: str, depth: int = 1) -> str:
    """List a folder's entries (dirs end with '/'), up to `depth` levels (max 3)."""
    root = confine(path)
    if not root.is_dir():
        return f"{root} is not a folder"
    depth = max(1, min(depth, 3))
    lines: list[str] = []
    for current, dirs, files in os.walk(root):
        level = len(Path(current).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        indent = "  " * level
        if level >= depth:
            dirs[:] = []
        for name in dirs:
            lines.append(f"{indent}{name}/")
        for name in sorted(files):
            try:
                size = os.path.getsize(os.path.join(current, name))
            except OSError as exc:
                logger.debug("Size of %s unavailable: %s", name, exc)
                size = -1
            lines.append(f"{indent}{name} ({size} B)")
        if len(lines) > 1500:
            lines.append("… (truncated)")
            break
    logger.info("list_dir %s depth=%d -> %d entries", root, depth, len(lines))
    return "\n".join(lines) or "(empty)"


@server.tool(annotations=READ)
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> str:
    """Read a text file with line numbers, from `start_line` (1-based), up to `max_lines`."""
    target = confine(path)
    try:
        if target.stat().st_size > MAX_FILE_BYTES:
            return f"{target} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB; read it in another way"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.warning("read_file %s failed: %s", target, exc)
        raise ToolError(f"Cannot read {target}: {exc}") from exc
    start = max(1, start_line)
    end = min(len(lines), start - 1 + max(1, min(max_lines, MAX_READ_LINES)))
    body = "\n".join(f"{index:>6}|{lines[index - 1]}" for index in range(start, end + 1))
    logger.info("read_file %s lines %d-%d of %d", target, start, end, len(lines))
    return f"{target} ({len(lines)} lines)\n{body}"


@server.tool(annotations=READ)
def search_text(path: str, pattern: str, glob: str = "*", max_results: int = 50) -> str:
    """Search a regex in text files under `path` matching `glob`; returns file:line: text."""
    root = confine(path)
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        logger.warning("search_text invalid regex %r: %s", pattern, exc)
        raise ToolError(f"Invalid regex: {exc}") from exc
    limit = max(1, min(max_results, MAX_SEARCH_RESULTS))
    hits: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if not fnmatch.fnmatch(name, glob):
                continue
            file_path = Path(current) / name
            try:
                if file_path.stat().st_size > MAX_FILE_BYTES:
                    continue
                with file_path.open(encoding="utf-8", errors="ignore") as handle:
                    for number, line in enumerate(handle, 1):
                        if regex.search(line):
                            hits.append(f"{file_path}:{number}: {line.strip()[:240]}")
                            if len(hits) >= limit:
                                return "\n".join(hits) + "\n… (limit reached)"
            except OSError as exc:
                logger.debug("search_text skipped %s: %s", file_path, exc)
                continue
    logger.info("search_text %r under %s -> %d hits", pattern, root, len(hits))
    return "\n".join(hits) or "no matches"


@server.tool(annotations=REVERSIBLE_WRITE)
def write_file(path: str, content: str) -> str:
    """Create or overwrite a text file (the previous version is backed up)."""
    target = confine(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = _backup(target)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        logger.error("write_file %s failed: %s", target, exc)
        raise ToolError(f"Cannot write {target}: {exc}") from exc
    logger.info("write_file %s (%d chars, backup=%s)", target, len(content), bool(backup))
    return f"Wrote {target} ({len(content)} chars)." + (f" Backup: {backup}" if backup else " New file.")


@server.tool(annotations=REVERSIBLE_WRITE)
def edit_file(path: str, old_text: str, new_text: str) -> str:
    """Replace one exact, unique occurrence of `old_text` with `new_text` (backup kept)."""
    target = confine(path)
    try:
        original = target.read_text(encoding="utf-8")
        count = original.count(old_text)
        if count != 1:
            return f"old_text must match exactly once; found {count} matches. Read the file and use a longer snippet."
        backup = _backup(target)
        target.write_text(original.replace(old_text, new_text, 1), encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("edit_file %s failed: %s", target, exc)
        raise ToolError(f"Cannot edit {target}: {exc}") from exc
    logger.info("edit_file %s (backup %s)", target, backup)
    return f"Edited {target}. Backup: {backup}"


@server.tool(annotations=DESTRUCTIVE)
def run_command(command: str, cwd: str, timeout_seconds: int = 120) -> str:
    """Run a PowerShell command in `cwd` (inside a workspace root) and return exit code and output."""
    folder = confine(cwd)
    timeout = max(5, min(timeout_seconds, COMMAND_TIMEOUT_SECONDS))
    logger.info("run_command in %s: %s", folder, command[:200])
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=folder, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        logger.warning("run_command timed out after %ds", timeout)
        return f"Command timed out after {timeout}s"
    except OSError as exc:
        logger.error("run_command could not start: %s", exc)
        return f"Command could not start: {exc}"
    output = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    if len(output) > COMMAND_OUTPUT_CHARS:
        output = output[:COMMAND_OUTPUT_CHARS] + "\n… (truncated)"
    return f"exit code {proc.returncode}\n{output}"


@server.tool(annotations=DESTRUCTIVE)
def delete_path(path: str) -> str:
    """Delete a file (backed up first) or an empty folder."""
    target = confine(path)
    if target in configured_roots():
        return "Refusing to delete a workspace root."
    try:
        if target.is_dir():
            target.rmdir()
            logger.info("delete_path removed empty folder %s", target)
            return f"Deleted empty folder {target}"
        backup = _backup(target)
        target.unlink()
    except OSError as exc:
        logger.error("delete_path %s failed: %s", target, exc)
        raise ToolError(f"Cannot delete {target}: {exc}") from exc
    logger.info("delete_path removed %s (backup %s)", target, backup)
    return f"Deleted {target}. Backup: {backup}"


if __name__ == "__main__":
    server.run()
