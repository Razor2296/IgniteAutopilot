"""Send Autopilot's owner the result of a failed dbt duplicate audit."""

import argparse
import asyncio
import json
from pathlib import Path

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.integrations.notifier import EmailNotifier, subject_line

logger = get_logger("dbt_duplicate_audit")


def failed_checks(artifact: Path) -> list[tuple[str, int]]:
    """Return check names and group counts from a dbt run artifact."""
    try:
        results = json.loads(artifact.read_text(encoding="utf-8"))["results"]
        return [(row["unique_id"], row["failures"]) for row in results if row["status"] == "fail" and row["failures"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("dbt did not produce a readable audit result (%s)", type(exc).__name__)
        return []


async def notify(target: str, artifact: Path) -> bool:
    """Alert on actual duplicates or on an audit that could not verify the data."""
    checks = failed_checks(artifact)
    title = tr("dbt_email_duplicates" if checks else "dbt_email_failed")
    lead = tr("dbt_email_duplicates_detail" if checks else "dbt_email_failed_detail")
    details = "\n".join(f"- {name}: {count}" for name, count in checks)
    notifier = EmailNotifier()
    return await notifier.send(notifier.recipient, subject_line(f"{title} · {target}"), f"{lead}\n\n{details}".strip())


def main() -> int:
    """Read the audit result and return a delivery exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("erp", "neon"))
    parser.add_argument("artifact", type=Path)
    args = parser.parse_args()
    return 0 if asyncio.run(notify(args.target, args.artifact)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
