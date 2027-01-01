"""Guard against idle Neon polling outside the desktop reconciliation windows."""

import ast
from pathlib import Path


def test_recovery_matches_lima_windows() -> None:
    """Compare the deployed decorator's UTC hours with the versioned Lima schedule."""
    project = Path(__file__).resolve().parents[1]
    settings = (project.parents[1] / "app/config/autopilot.env").read_text(encoding="utf-8")
    times = next(line.split("=", 1)[1] for line in settings.splitlines()
                 if line.startswith("AUTOPILOT_RECONCILE_TIMES="))
    windows = times.split(";")
    assert len(windows) == 6
    assert all(slot.endswith(":00") for slot in windows)
    utc_hours = sorted((int(slot[:2]) + 5) % 24 for slot in windows)
    module = ast.parse((project / "function_app.py").read_text(encoding="utf-8"))
    triggers = [node for node in ast.walk(module) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == "timer_trigger"]
    trigger, = triggers
    options = {arg.arg: ast.literal_eval(arg.value) for arg in trigger.keywords}
    assert options["schedule"] == f"0 0 {','.join(map(str, utc_hours))} * * *"
    assert not options.get("run_on_startup")
