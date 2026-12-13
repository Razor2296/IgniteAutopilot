"""Pure validation helpers for the payment ingestion Function's event contract."""

import re
from urllib.parse import unquote, urlparse


class UnknownAttachmentTemplate(ValueError):
    """The attachment needs classification or manual review before extraction."""


def event_topic_matches_storage_source(topic: str, storage_account_resource_id: str) -> bool:
    """Return whether an Event Grid topic identifies the configured Storage account source."""
    expected = storage_account_resource_id.strip()
    return bool(expected) and topic.strip().casefold() == expected.casefold()


def validate_blob_event(
    event_type: str,
    topic: str,
    storage_account_resource_id: str,
    data_url: str,
    storage_account_url: str,
    raw_container: str,
) -> tuple[str, str]:
    """Validate a BlobCreated event and return its container and decoded blob name."""
    if event_type != "Microsoft.Storage.BlobCreated":
        raise ValueError("Unsupported Event Grid event type")
    if not event_topic_matches_storage_source(topic, storage_account_resource_id):
        raise ValueError("Event topic does not match the configured Storage account")

    parsed = urlparse(data_url)
    expected = urlparse(storage_account_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.netloc.casefold() != expected.netloc.casefold():
        raise ValueError("Event URL is outside the configured Blob Storage account")

    segments = [unquote(segment) for segment in parsed.path.split("/") if segment]
    if len(segments) < 2:
        raise ValueError("Event URL does not contain a container and blob name")
    container, blob_name = segments[0], "/".join(segments[1:])
    if not blob_name:
        raise ValueError("Event URL does not contain a blob name")
    if container != raw_container:
        raise ValueError("Event URL is outside the configured raw-document container")
    return container, blob_name


def template_for_file_name(file_name: str, template_hints: dict[str, list[str]]) -> str:
    """Select a configured Ignite API template from an attachment name."""
    normalized_name = file_name.casefold().replace("_", " ")
    if "Invoice_Standard" in template_hints and re.fullmatch(r"[0-9]{11}-(?:01|03)-[fb][a-z0-9]{3}-[0-9]+\.(?:pdf|xml)", normalized_name):
        return "Invoice_Standard"
    for template, keywords in template_hints.items():
        if any(keyword.casefold().replace("_", " ") in normalized_name for keyword in keywords):
            return template
    raise UnknownAttachmentTemplate(f"Attachment filename does not identify an extraction template: {file_name}")


def should_start_document_processing(document_status: str, has_retryable_sibling: bool) -> bool:
    """Claim one extraction per Neon document, regardless of Event Grid event IDs."""
    return document_status not in {"extracted", "reconciled"} and not has_retryable_sibling
