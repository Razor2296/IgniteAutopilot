"""Guard against idle Neon polling outside the desktop reconciliation windows."""

import ast
from pathlib import Path

import pytest
from scripts.azure.payment_ingestion.recovery_schedule import DEFAULTS, TIMES_ENV, configured_times, recovery_schedule


def test_recovery_matches_lima_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load the checked-in schedule independently of the developer's environment."""
    monkeypatch.delenv(TIMES_ENV, raising=False)
    assert recovery_schedule(configured_times()) == "0 0 0,5,8,13,17,21 * * *"


def test_override_wraps_midnight_and_deduplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Respect deployment overrides including whitespace and repeated windows."""
    monkeypatch.setenv(TIMES_ENV, " 19:15;18:15;19:15; ")
    assert recovery_schedule(configured_times()) == "0 15 0,23 * * *"


@pytest.mark.parametrize("times", ["", " ; ", "24:00", "00:60", "invalid", "12:00;13:30", "00:00;*/5"])
def test_invalid_schedule_stops_deployment(times: str) -> None:
    """Never silently add recovery runs or fall back to frequent polling."""
    with pytest.raises(ValueError):
        recovery_schedule(times)


def test_timer_uses_provisioned_setting() -> None:
    """Check that the isolated Azure package and deployment agree on the binding."""
    project = Path(__file__).resolve().parents[1]
    module = ast.parse((project / "function_app.py").read_text(encoding="utf-8"))
    triggers = [node for node in ast.walk(module) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == "timer_trigger"]
    trigger, = triggers
    options = {arg.arg: ast.literal_eval(arg.value) for arg in trigger.keywords}
    assert options["schedule"] == "%AUTOPILOT_FUNCTION_RECOVERY_SCHEDULE%"
    assert options["use_monitor"] and not options.get("run_on_startup")
    template = (DEFAULTS.parents[2] / "scripts/azure/payment_ingestion/main.bicep").read_text(encoding="utf-8")
    assert "name: 'AUTOPILOT_FUNCTION_RECOVERY_SCHEDULE', value: recoverySchedule" in template
