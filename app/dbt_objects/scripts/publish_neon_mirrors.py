"""Publish Neon dbt outputs to the configured Azure SQL mirrors."""

from backend.core.logging_setup import get_logger
from backend.core.settings import get_settings
from mcp_servers.business import flow_store, reconciliation_mirror

logger = get_logger("dbt_neon_mirrors")


def main() -> int:
    """Publish invoice extractions and eligible pending reconciliation results."""
    try:
        get_settings()
        if not reconciliation_mirror.enabled():
            raise RuntimeError("Azure SQL reconciliation mirror is not configured.")
        with flow_store.connect() as neon:
            reconciliation_mirror.publish_invoice_extractions(neon)
            reconciliation_mirror.publish_pending(neon, refresh_extractions=False)
            reconciliation_mirror.publish_test_runs(neon)
            if neon.execute(
                """select exists (select 1 from rpt_conciliacion.rpt_flow_lotes_publicables) or exists (
                       select 1 from ignite_flow.reconciliation_runs
                       where es_prueba and status = 'done' and report_ready and azure_mirror_pending
                   ) as pending"""
            ).fetchone()["pending"]:
                logger.error("Eligible reconciliation runs remain pending in the Azure SQL mirror")
                return 1
    except (*reconciliation_mirror.MIRROR_ERRORS, OSError, RuntimeError) as exc:
        logger.error("Neon mirror publication failed (%s)", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
