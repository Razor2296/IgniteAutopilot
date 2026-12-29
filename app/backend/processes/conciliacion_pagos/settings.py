"""Payment intake and reconciliation settings from the shared environment layers."""

from pydantic import BaseModel, Field

from backend.core.logging_setup import get_logger
from backend.core.settings import _env_bool, _env_choice, _env_int, _env_list, get_settings

logger = get_logger(__name__)


class PaymentSettings(BaseModel):
    """Configuration used only by the payment workflow."""

    report_language: str = Field(description="Language of reconciliation results: 'en', or 'es' only when the user asks for Spanish.")
    bank_charge_keywords: list[str] = Field(description="Words that mark an unmatched bank movement as a bank charge.")
    flow_stale_batch_minutes: int = Field(description="An open payment-flow batch older than this is closed (interrupted pass).")
    flow_retry_after_minutes: int = Field(description="An email attachment still 'received' this long is extracted again.")
    flow_retry_batch: int = Field(description="Interrupted attachments retried per payment-flow pass.")
    blob_ingestion_enabled: bool = Field(description="Upload validated Gmail payment attachments to Blob Storage for Event Grid processing.")
    flow_reads_local_sources: bool = Field(
        description="This node can read the PC's reconciliation sources (local SQL Server, files); the cloud node cannot and leaves "
                    "the reconciliation to the desktop.")
    reconcile_times: list[str] = Field(description="Local 'HH:MM' times of the scheduled payment intake + reconciliation (registry schedule `payment_reconciliation`).")


def payment_settings() -> PaymentSettings:
    """Resolve case values after the shared environment files have been loaded."""
    get_settings()
    return PaymentSettings(
        report_language=_env_choice("AUTOPILOT_REPORT_LANGUAGE", ("en", "es"), "en"),
        bank_charge_keywords=_env_list("AUTOPILOT_BANK_CHARGE_KEYWORDS"),
        flow_stale_batch_minutes=_env_int("AUTOPILOT_FLOW_STALE_BATCH_MINUTES", 30),
        flow_retry_after_minutes=_env_int("AUTOPILOT_FLOW_RETRY_AFTER_MINUTES", 10),
        flow_retry_batch=_env_int("AUTOPILOT_FLOW_RETRY_BATCH", 5),
        blob_ingestion_enabled=_env_bool("AUTOPILOT_BLOB_INGESTION_ENABLED", False),
        flow_reads_local_sources=_env_bool("AUTOPILOT_FLOW_READS_LOCAL_SOURCES", True),
        reconcile_times=_env_list("AUTOPILOT_RECONCILE_TIMES"),
    )
