"""Generate the Azure timer expression from the desktop reconciliation windows."""

import os
import re
import sys
from pathlib import Path

TIMES_ENV = "AUTOPILOT_RECONCILE_TIMES"
"""Semicolon-separated local payment windows shared with the desktop scheduler."""

DEFAULTS = Path(__file__).resolve().parents[3] / "app/config/autopilot.env"
"""Repository defaults used when the deployment environment has no override."""

LIMA_UTC_OFFSET_HOURS = -5
"""Lima uses UTC-05 year-round. Flex Consumption evaluates timer expressions in UTC."""


def configured_times() -> str:
    """Read only the reconciliation setting, honoring an explicit deployment override.

    Raises:
        OSError: The repository defaults cannot be read.
        ValueError: The schedule is missing or ambiguous.
    """
    if TIMES_ENV in os.environ:
        return os.environ[TIMES_ENV]
    lines = DEFAULTS.read_text(encoding="utf-8-sig").splitlines()
    values = [line.partition("=")[2] for line in lines if line.startswith(f"{TIMES_ENV}=")]
    if len(values) != 1:
        raise ValueError(f"Expected one {TIMES_ENV} setting in {DEFAULTS}")
    return values[0]


def recovery_schedule(times: str) -> str:
    """Return one exact daily UTC schedule, rejecting unintended hour/minute combinations."""
    windows = set()
    for item in times.split(";"):
        slot = item.strip()
        if not slot:
            continue
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", slot):
            raise ValueError(f"Expected HH:MM windows in {TIMES_ENV}")
        hour, minute = map(int, slot.split(":"))
        windows.add(((hour - LIMA_UTC_OFFSET_HOURS) % 24, minute))
    if not windows:
        raise ValueError(f"{TIMES_ENV} must include at least one window")
    hours = sorted({hour for hour, _ in windows})
    minutes = sorted({minute for _, minute in windows})
    if len(hours) * len(minutes) != len(windows):
        raise ValueError("One Azure timer would introduce extra recovery windows. Use a common minute.")
    return f"0 {','.join(map(str, minutes))} {','.join(map(str, hours))} * * *"


if __name__ == "__main__":
    try:
        sys.stdout.write(recovery_schedule(configured_times()) + "\n")
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
