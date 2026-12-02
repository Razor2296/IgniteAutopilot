"""Unit tests for validating the Storage resource ID carried by BlobCreated events."""

import pytest
from functions.payment_ingestion.event_contract import (
    event_topic_matches_storage_source,
    should_start_document_processing,
    template_for_file_name,
    validate_blob_event,
)

STORAGE_ID = "/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/payments"
STORAGE_URL = "https://payments.blob.core.windows.net"
EVENT_URL = f"{STORAGE_URL}/raw-documents/ab/sha256%20file.pdf"


def validate(**overrides: str) -> tuple[str, str]:
    """Validate a representative Storage BlobCreated event with optional changed fields."""
    values = {
        "event_type": "Microsoft.Storage.BlobCreated",
        "topic": STORAGE_ID,
        "storage_account_resource_id": STORAGE_ID,
        "data_url": EVENT_URL,
        "storage_account_url": STORAGE_URL,
        "raw_container": "raw-documents",
    }
    values.update(overrides)
    return validate_blob_event(**values)


def test_blob_event_topic_matches_storage_account_resource_id() -> None:
    """Accept the source account resource ID sent in a Storage BlobCreated event."""
    storage_id = STORAGE_ID

    assert event_topic_matches_storage_source(storage_id, storage_id)


def test_system_topic_resource_id_is_not_the_blob_event_source() -> None:
    """Reject the Event Grid system topic ID when the event identifies Storage as its source."""
    storage_id = STORAGE_ID
    system_topic_id = "/subscriptions/sub/resourceGroups/rg/providers/Microsoft.EventGrid/systemTopics/payments-topic"

    assert not event_topic_matches_storage_source(storage_id, system_topic_id)


def test_blob_event_topic_comparison_is_case_insensitive() -> None:
    """Compare Azure resource IDs without depending on their casing."""
    event_topic = "/subscriptions/SUB/resourceGroups/RG/providers/Microsoft.Storage/storageAccounts/Payments"
    expected = "/subscriptions/sub/resourcegroups/rg/providers/microsoft.storage/storageaccounts/payments"

    assert event_topic_matches_storage_source(event_topic, expected)


def test_empty_expected_storage_id_never_matches() -> None:
    """Reject events when the Storage source setting is empty."""
    assert not event_topic_matches_storage_source("/subscriptions/sub/storageAccounts/payments", "  ")


def test_valid_event_returns_expected_container_and_decoded_blob_path() -> None:
    """Accept a Storage event for the configured account/container and decode its blob path."""
    assert validate() == ("raw-documents", "ab/sha256 file.pdf")


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"event_type": "Microsoft.Storage.BlobDeleted"}, "Unsupported Event Grid event type"),
        ({"topic": "/subscriptions/sub/providers/Microsoft.EventGrid/systemTopics/payments"}, "topic"),
        ({"data_url": "http://payments.blob.core.windows.net/raw-documents/a.pdf"}, "outside the configured Blob Storage account"),
        ({"data_url": "https://attacker.blob.core.windows.net/raw-documents/a.pdf"}, "outside the configured Blob Storage account"),
        ({"data_url": "https://payments.blob.core.windows.net/other/a.pdf"}, "outside the configured raw-document container"),
        ({"data_url": "https://payments.blob.core.windows.net/raw-documents"}, "container and blob name"),
    ],
)
def test_invalid_event_is_rejected_before_blob_download(override: dict[str, str], message: str) -> None:
    """Reject events with mismatched type, source, URL or container before processing."""
    with pytest.raises(ValueError, match=message):
        validate(**override)


@pytest.mark.parametrize(
    ("file_name", "expected"),
    [
        ("FACTURA_E2E-FAC-2026-001.txt", "Invoice_Standard"),
        ("COMPROBANTE_E2E-FAC-2026-001.txt", "Payment_Receipt"),
        ("estado_de_cuenta_noviembre.csv", "Bank_Statement"),
        ("factura_pagada_001.pdf", "Invoice_Standard"),
        ("20100130204-03-BB64-64501989.pdf", "Invoice_Standard"),
        ("20100130204-03-BB64-64501989.xml", "Invoice_Standard"),
    ],
)
def test_template_is_selected_from_configured_file_name_hints(file_name: str, expected: str) -> None:
    """Route supported payment document names to concrete Ignite API templates."""
    hints = {
        "Invoice_Standard": ["factura", "invoice", "boleta", "fact-", "f001"],
        "Payment_Receipt": ["comprobante", "voucher", "payment", "transferencia", "pago"],
        "Bank_Statement": ["estado_cuenta", "estado de cuenta", "extracto", "statement", "movimientos"],
    }

    assert template_for_file_name(file_name, hints) == expected


def test_unknown_file_name_does_not_send_a_nonexistent_auto_template() -> None:
    """Fail with an actionable error instead of asking Ignite API for auto.json."""
    with pytest.raises(ValueError, match="does not identify an extraction template"):
        template_for_file_name("attachment.pdf", {"Invoice_Standard": ["factura"]})


@pytest.mark.parametrize(
    ("status", "has_retryable_sibling", "expected"),
    [
        ("received", False, True),
        ("failed", False, True),
        ("received", True, False),
        ("extracted", False, False),
        ("reconciled", False, False),
    ],
)
def test_document_level_idempotency_claim(status: str, has_retryable_sibling: bool, expected: bool) -> None:
    """Permit one active delivery per document and skip documents already extracted."""
    assert should_start_document_processing(status, has_retryable_sibling) is expected
