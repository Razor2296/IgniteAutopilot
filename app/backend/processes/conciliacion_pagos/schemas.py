"""Payment-specific notification fields and durable decision mail."""

from typing import Any, Literal

from pydantic import Field

from backend.core.logging_setup import get_logger
from backend.core.schemas import RunNotification

logger = get_logger(__name__)


class PaymentNotification(RunNotification):
    """Preserve the flat JSON layout of previously queued decisions."""

    decision_status: Literal["pending", "confirming", "approved", "rejected"] | None = Field(
        default=None, description="Persisted owner decision state for reconciliation notifications.")
    advisory: bool = Field(default=False, description="The decision concerns a recommendation only.")
    operational: bool = Field(default=False, description="True for a live proposal.")
    items: list[dict[str, Any]] = Field(default_factory=list, description="Business outcomes for the decision email.")
    azure_mirror: str = Field(default="", description="Azure SQL publication status reported by reconciliation.")
    pending_steps: list[str] = Field(default_factory=list, description="Unconfirmed steps after the reconciliation report was generated.")
    review_notice: str = Field(default="", description="Owner review request grounded in the reconciliation outcome.")
    documents: list[str] = Field(default_factory=list, description="Per-document result lines from the reconciliation output.")
    batch_id: str = Field(default="", description="Reconciliation batch / lote identifier when known.")
