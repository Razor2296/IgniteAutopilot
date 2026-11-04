"""System MCP server: machine health, processes, installed programs and launching apps."""

import json
import os
import subprocess
import winreg
from typing import Any

import psutil
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mcp_servers.shared.common import NO_WINDOW, setup_server_logging

logger = setup_server_logging("system")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

LAUNCH = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Opening an app or file changes nothing persistent (policy: auto)."""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
"""Annotation of tools that can lose work (killing processes)."""

UNINSTALL_KEYS = (
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
)
"""Registry locations that list installed programs."""

PROTECTED_PROCESSES = {"system", "csrss.exe", "wininit.exe", "winlogon.exe", "lsass.exe", "services.exe", "smss.exe"}
"""Processes kill_process refuses to touch."""

# Package families we surface first for autonomous tasks (Store / sideload).
PRIORITY_APPX = (
    "AppleInc.AppleMusicWin",
    "5319275A.WhatsAppDesktop",
    "MP2E.ZoomWorkplace",
    "MSTeams",
    "SpotifyAB.SpotifyMusic",
)
"""UWP / Store packages preferred when listing store apps."""

server = MCPServer("system", instructions="Windows machine health, processes, installed programs and launching apps.")


def _registry_value(key: Any, name: str) -> str:
    """Read one string value of a registry key ('' when missing)."""
    try:
        return str(winreg.QueryValueEx(key, name)[0])
    except OSError:
        logger.debug("Registry value %s missing", name)
        return ""


def read_installed_programs() -> list[dict[str, str]]:
    """Return installed programs (name, version, publisher, install location) from the registry."""
    programs: dict[str, dict[str, str]] = {}
    for hive, key_path in UNINSTALL_KEYS:
        try:
            key = winreg.OpenKey(hive, key_path)
        except OSError as exc:
            logger.debug("Uninstall key %s not available: %s", key_path, exc)
            continue
        with key:
            for index in range(winreg.QueryInfoKey(key)[0]):
                try:
                    with winreg.OpenKey(key, winreg.EnumKey(key, index)) as sub:
                        name = _registry_value(sub, "DisplayName")
                        if name and not _registry_value(sub, "SystemComponent") == "1":
                            programs[name.lower()] = {
                                "name": name, "version": _registry_value(sub, "DisplayVersion"),
                                "publisher": _registry_value(sub, "Publisher"), "location": _registry_value(sub, "InstallLocation"),
                            }
                except OSError as exc:
                    logger.debug("Skipping unreadable uninstall entry %d: %s", index, exc)
                    continue
    return sorted(programs.values(), key=lambda item: item["name"].lower())


def read_store_apps() -> list[dict[str, str]]:
    """Return installed Store / UWP packages via `Get-AppxPackage` (name, package family, version)."""
    try:
        completed = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-AppxPackage | Select-Object Name, PackageFamilyName, Version | ConvertTo-Json -Compress",
            ],
            capture_output=True, text=True, timeout=60, check=False, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Get-AppxPackage failed: %s", exc)
        return []
    if completed.returncode != 0 or not completed.stdout.strip():
        logger.warning("Get-AppxPackage exit %s", completed.returncode)
        return []
    try:
        payload = json.loads(completed.stdout)
    except ValueError as exc:
        logger.warning("Appx JSON parse failed: %s", exc)
        return []
    if isinstance(payload, dict):
        payload = [payload]
    apps: list[dict[str, str]] = []
    for item in payload:
        name = str(item.get("Name") or "")
        if not name:
            continue
        apps.append({
            "name": name,
            "family": str(item.get("PackageFamilyName") or ""),
            "version": str(item.get("Version") or ""),
        })
    apps.sort(key=lambda item: (0 if any(item["name"].startswith(p) for p in PRIORITY_APPX) else 1, item["name"].lower()))
    return apps


@server.tool(annotations=READ)
def system_health() -> str:
    """Return CPU, RAM, disks, battery and uptime."""
    memory = psutil.virtual_memory()
    lines = [f"CPU: {psutil.cpu_percent(interval=0.5):.0f}% ({psutil.cpu_count()} cores)",
             f"RAM: {memory.percent:.0f}% of {memory.total / 2**30:.1f} GB"]
    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError as exc:
            logger.debug("Disk %s not readable: %s", part.mountpoint, exc)
            continue
        lines.append(f"Disk {part.mountpoint}: {usage.percent:.0f}% used, {usage.free / 2**30:.1f} GB free")
    battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    if battery:
        lines.append(f"Battery: {battery.percent:.0f}% ({'charging' if battery.power_plugged else 'on battery'})")
    logger.info("system_health requested")
    return "\n".join(lines)


@server.tool(annotations=READ)
def list_processes(sort_by: str = "memory", top: int = 15) -> str:
    """List the top processes by `memory` or `cpu`."""
    procs = []
    for proc in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
        info = proc.info
        rss = info["memory_info"].rss if info.get("memory_info") else 0
        procs.append((info["pid"], info.get("name") or "?", rss, info.get("cpu_percent") or 0.0))
    key = 3 if sort_by == "cpu" else 2
    procs.sort(key=lambda item: item[key], reverse=True)
    return "\n".join(f"{pid:>7} {name:<40} {rss / 2**20:>8.0f} MB  {cpu:>5.1f}% CPU" for pid, name, rss, cpu in procs[: max(1, min(top, 60))])


@server.tool(annotations=READ)
def installed_programs(name_filter: str = "") -> str:
    """List installed Win32 programs, optionally filtered by a substring of the name."""
    needle = name_filter.lower().strip()
    rows = [p for p in read_installed_programs() if needle in p["name"].lower()]
    logger.info("installed_programs filter=%r -> %d", needle, len(rows))
    return "\n".join(f"{p['name']} {p['version']} — {p['publisher']}" + (f" [{p['location']}]" if p["location"] else "") for p in rows[:300]) or "no programs found"


@server.tool(annotations=READ)
def store_apps(name_filter: str = "") -> str:
    """List Store / UWP apps (Apple Music, WhatsApp, Teams, …), optionally filtered by name."""
    needle = name_filter.lower().strip()
    rows = [a for a in read_store_apps() if not needle or needle in a["name"].lower() or needle in a["family"].lower()]
    logger.info("store_apps filter=%r -> %d", needle, len(rows))
    return "\n".join(
        f"{a['name']} {a['version']} — family {a['family']}" for a in rows[:300]
    ) or "no store apps found"


@server.tool(annotations=LAUNCH)
def open_app_or_file(target: str, arguments: str = "") -> str:
    """Open an installed app (name, exe path, URI like spotify:, or shell:AppsFolder\\Family!App)."""
    logger.info("open_app_or_file %s %s", target, arguments[:100])
    try:
        if arguments:
            subprocess.Popen(["cmd", "/c", "start", "", target, *arguments.split()], close_fds=True, creationflags=NO_WINDOW)
        else:
            os.startfile(target)  # noqa: S606 - user-requested launch, risk handled by policy
    except OSError as exc:
        logger.warning("open_app_or_file %s failed: %s", target, exc)
        return f"Could not open {target}: {exc}"
    return f"Opened {target}"


@server.tool(annotations=DESTRUCTIVE)
def kill_process(pid: int) -> str:
    """Terminate a process by PID (unsaved work in it is lost)."""
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        if name.lower() in PROTECTED_PROCESSES:
            return f"Refusing to kill protected process {name}"
        proc.terminate()
        proc.wait(timeout=10)
    except (psutil.Error, OSError) as exc:
        logger.warning("kill_process %d failed: %s", pid, exc)
        return f"Could not terminate {pid}: {exc}"
    logger.info("kill_process %d (%s)", pid, name)
    return f"Terminated {name} ({pid})"


if __name__ == "__main__":
    server.run()
