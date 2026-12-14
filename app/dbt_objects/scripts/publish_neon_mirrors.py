"""Publish Neon dbt outputs to the configured Azure SQL mirrors for explicit run ids only."""

import argparse
import sys

from backend.core.logging_setup import get_logger
from backend.core.settings import get_settings
from mcp_servers.business import flow_store, reconciliation_mirror

logger = get_logger("dbt_neon_mirrors")

EXIT_OK = 0
"""At least one named run published successfully."""

EXIT_SYNC_FAILED = 1
"""Azure SQL synchronization failed (driver, credentials, dbt, or network)."""

EXIT_EMPTY = 2
"""Named run(s) had nothing pending to publish (empty queue for those ids)."""

EXIT_USAGE = 3
"""Caller omitted the required --run-id (open-ended sweeps are refused)."""


def main(argv: list[str] | None = None) -> int:
    """Publish invoice extractions and only the named reconciliation run ids."""
    parser = argparse.ArgumentParser(description="Publish Azure SQL mirrors for explicit reconciliation run ids.")
    parser.add_argument(
        "--run-id", action="append", dest="run_ids", metavar="UUID", required=True,
        help="Reconciliation run id to publish (repeat for several). Historical lots stay pending unless named.",
    )
    args = parser.parse_args(argv)
    targets = [value.strip() for value in args.run_ids if value and value.strip()]
    if not targets:
        logger.error("Refusing Azure SQL publication without an explicit --run-id")
        return EXIT_USAGE
    try:
        get_settings()
        if not reconciliation_mirror.enabled():
            raise RuntimeError("Azure SQL reconciliation mirror is not configured.")
        if not reconciliation_mirror.publishes_locally():
            raise RuntimeError("Azure SQL publication must run on the cloud node with managed identity.")
        confirmed: set[str] = set()
        with flow_store.connect() as neon:
            reconciliation_mirror.publish_invoice_extractions(neon)
            for run_id in targets:
                confirmed |= reconciliation_mirror.publish_pending(
                    neon, run_id=run_id, refresh_extractions=False, raise_on_error=True,
                )
                confirmed |= reconciliation_mirror.publish_test_runs(neon, run_id=run_id, raise_on_error=True)
        if not confirmed:
            logger.info("Empty mirror queue for run id(s): %s", ", ".join(targets))
            return EXIT_EMPTY
        logger.info("Published %d reconciliation run(s) to Azure SQL", len(confirmed))
        return EXIT_OK
    except (*reconciliation_mirror.MIRROR_ERRORS, OSError, RuntimeError, ValueError) as exc:
        logger.error("Neon mirror publication failed (%s)", type(exc).__name__)
        return EXIT_SYNC_FAILED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
