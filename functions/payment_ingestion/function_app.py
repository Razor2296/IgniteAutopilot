"""Event Grid handler for documents uploaded to Autopilot's raw-document container."""

import hashlib
import json
import logging
import mimetypes
import os
import re
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

import azure.functions as func
import httpx
import psycopg
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from event_contract import UnknownAttachmentTemplate, should_start_document_processing, template_for_file_name, validate_blob_event
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from ubl_invoice import extract_ubl_invoice

logger = logging.getLogger("autopilot.payment_ingestion")
app = func.FunctionApp()

DATABASE_URL_ENV = "AUTOPILOT_DATABASE_URL"
"""Neon connection string injected into the Function App at deployment."""

STORAGE_ACCOUNT_URL_ENV = "AUTOPILOT_BLOB_ACCOUNT_URL"
"""Blob Storage account URL used to validate event URLs and download files."""

RAW_CONTAINER_ENV = "AUTOPILOT_BLOB_RAW_CONTAINER"
"""Container that receives validated Gmail attachments."""

IGNITE_URL_ENV = "IGNITE_API_URL"
"""Ignite API base URL used to extract uploaded documents."""

IGNITE_KEY_ENV = "IGNITE_API_KEY"
"""Ignite API key provided through Key Vault reference."""

APIM_KEY_ENV = "AUTOPILOT_APIM_IGNITE_KEY"
"""API-scoped subscription for authenticated uploads and job polling."""

MAX_EVENT_BYTES_ENV = "AUTOPILOT_FUNCTION_MAX_DOCUMENT_BYTES"
"""Upper bound for one downloaded event document."""

EVENT_RETRY_SECONDS_ENV = "AUTOPILOT_FUNCTION_RETRY_AFTER_SECONDS"
"""Delay recorded before a failed event can be recovered by the timer."""

RECOVERY_MAX_ATTEMPTS_ENV = "AUTOPILOT_FUNCTION_RECOVERY_MAX_ATTEMPTS"
"""Maximum recovery-timer attempts for an event before it is marked dead-lettered in Neon."""

STORAGE_RESOURCE_ID_ENV = "AUTOPILOT_BLOB_RESOURCE_ID"
"""ARM resource identifier for the Blob Storage account, stored as safe service metadata."""

EVENTGRID_TOPIC_ID_ENV = "AUTOPILOT_EVENTGRID_TOPIC_RESOURCE_ID"
"""ARM resource identifier for the Event Grid system topic, stored as safe service metadata."""

FUNCTION_RESOURCE_ID_ENV = "AUTOPILOT_FUNCTION_RESOURCE_ID"
"""ARM resource identifier for this Function App, stored as safe service metadata."""

APPINSIGHTS_RESOURCE_ID_ENV = "AUTOPILOT_APPINSIGHTS_RESOURCE_ID"
"""ARM resource identifier for Application Insights, stored as safe service metadata."""

AZURE_REGION_ENV = "AUTOPILOT_AZURE_REGION"
"""Azure region hosting the event-driven payment services."""

def _required(name: str) -> str:
    """Return a required setting or raise a configuration error."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


def _event_parts(event: func.EventGridEvent) -> tuple[str, str, str]:
    """Validate a BlobCreated event and return event id, blob name and container."""
    data = event.get_json()
    if not isinstance(data, dict):
        raise ValueError("Event data is not a JSON object")
    container, blob_name = validate_blob_event(
        str(event.event_type or ""),
        str(event.topic or ""),
        _required(STORAGE_RESOURCE_ID_ENV),
        str(data.get("url") or ""),
        _required(STORAGE_ACCOUNT_URL_ENV),
        _required(RAW_CONTAINER_ENV),
    )
    return event.id, blob_name, container


def _download_blob(blob_name: str, container: str) -> tuple[bytes, dict[str, str]]:
    """Download a bounded blob using the Function App managed identity."""
    client = BlobServiceClient(account_url=_required(STORAGE_ACCOUNT_URL_ENV), credential=DefaultAzureCredential())
    try:
        blob = client.get_blob_client(container=container, blob=blob_name)
        properties = blob.get_blob_properties()
        maximum = int(_required(MAX_EVENT_BYTES_ENV))
        if properties.size <= 0 or properties.size > maximum:
            raise ValueError("Blob size is empty or exceeds the configured processing limit")
        content = blob.download_blob(max_concurrency=2).readall()
        return content, dict(properties.metadata or {})
    finally:
        client.close()


def _extract(content: bytes, file_name: str, template: str) -> dict:
    """Submit the file to Ignite API and poll asynchronous extraction jobs."""
    if template == "Invoice_Standard" and Path(file_name).suffix.casefold() == ".xml":
        return extract_ubl_invoice(content, template)
    base_url = _required(IGNITE_URL_ENV).rstrip("/")
    headers = {"X-API-Key": _required(IGNITE_KEY_ENV), "Ocp-Apim-Subscription-Key": _required(APIM_KEY_ENV)}
    timeout = httpx.Timeout(270, connect=15)
    with httpx.Client(timeout=timeout, headers=headers) as client:
        response = client.post(
            f"{base_url}/api/v1/extract",
            params={"mode": "auto"},
            data={"template_name": template},
            files={"file": (file_name, content, mimetypes.guess_type(file_name)[0] or "application/octet-stream")},
        )
        response.raise_for_status()
        result = response.json()
        if response.status_code != 202:
            return result
        job_id = str(result.get("job_id") or result.get("id") or "")
        if not job_id:
            raise RuntimeError("Ignite API accepted a job without returning its id")
        deadline = time.monotonic() + timeout.read
        while time.monotonic() < deadline:
            time.sleep(3)
            poll = client.get(f"{base_url}/api/v1/jobs/{job_id}")
            poll.raise_for_status()
            body = poll.json()
            status = str(body.get("status") or body.get("runtimeStatus") or "").lower()
            if status in {"completed", "success"}:
                return body.get("result") if isinstance(body.get("result"), dict) else body
            if status in {"failed", "canceled", "cancelled", "terminated"}:
                raise RuntimeError(f"Ignite API extraction failed with status {status}")
    raise TimeoutError("Ignite API extraction exceeded the Function processing budget")


def _rows(extracted_info: object) -> list[dict]:
    """Normalize Ignite API's row_N response into a list of field dictionaries."""
    if isinstance(extracted_info, list):
        values = extracted_info
    elif isinstance(extracted_info, dict):
        values = [extracted_info[key] for key in sorted(extracted_info)]
    else:
        values = []
    result = []
    for row in values:
        if not isinstance(row, dict):
            continue
        result.append({key: value.get("value") if isinstance(value, dict) and "value" in value else value for key, value in row.items()})
    return result


def _key_fields(doc_kind: str, rows: list[dict], file_name: str) -> dict:
    """Extract the Neon reconciliation columns from Ignite's standard payment templates."""
    del file_name

    def first(*keys: str) -> str:
        for row in rows:
            for key in keys:
                raw = row.get(key)
                value = "" if raw is None else str(raw).strip()
                if value and value.lower() not in {"no encontrado", "n/a", "null", "none"}:
                    return value
        return ""

    def amount(value: str) -> Decimal | None:
        cleaned = re.sub(r"[^0-9,().-]", "", value)
        if not cleaned or cleaned in {"-", ".", ","}:
            return None
        if "," in cleaned and "." in cleaned:
            cleaned = cleaned.replace(",", "") if cleaned.rfind(".") > cleaned.rfind(",") else cleaned.replace(".", "").replace(",", ".")
        elif "," in cleaned:
            tail = cleaned.rsplit(",", 1)[-1]
            cleaned = cleaned.replace(",", ".") if len(tail) <= 2 else cleaned.replace(",", "")
        if cleaned.startswith("(") and cleaned.endswith(")"):
            cleaned = "-" + cleaned[1:-1]
        try:
            return Decimal(cleaned).quantize(Decimal("0.01"))
        except InvalidOperation:
            return None

    def iso_date(value: str) -> str | None:
        if not value:
            return None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(value[:10], fmt).date().isoformat()
            except ValueError:
                continue
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            return None

    if doc_kind == "factura":
        fields = {role: first(*aliases) for role, aliases in _template_config()["invoice_field_aliases"].items()}
        return {**fields, "amount": amount(fields["amount"]), "doc_date": iso_date(fields["doc_date"])}
    if doc_kind == "comprobante_pago":
        return {"amount": amount(first("Monto_Total")), "currency": first("Moneda"),
                "doc_date": iso_date(first("fecha_pago", "Fecha_Transaccion")),
                "counterparty": first("Beneficiario", "Pagador"), "doc_number": first("Referencia_Pago")}
    return {"amount": None, "currency": "", "doc_date": None, "counterparty": "", "doc_number": ""}


def _persist(event: func.EventGridEvent, blob_name: str, metadata: dict[str, str], result: dict) -> bool:
    """Persist event, processing metadata and extracted fields idempotently in Neon."""
    dsn = _required(DATABASE_URL_ENV)
    document_id = metadata.get("document_id", "")
    sha256 = metadata.get("sha256", "")
    if not document_id or len(sha256) != 64:
        raise ValueError("Blob metadata lacks a document id or valid SHA-256")
    meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
    token_data = meta.get("tokens_consumed") if isinstance(meta.get("tokens_consumed"), dict) else {}
    extracted = result.get("extracted_info")
    rows = _rows(extracted)
    template = str(result.get("template_used") or result.get("template_name") or meta.get("template_used") or "")
    doc_kind = _document_kind(template)
    fields = _key_fields(doc_kind, rows, "")
    event_id = event.id
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        prior = conn.execute(
            "select status from ignite_flow.documents where id = %s and sha256 = %s for update",
            (document_id, sha256),
        ).fetchone()
        if not prior:
            raise ValueError("Event does not match a registered Neon document")
        conn.execute(
            """insert into ignite_flow.event_deliveries(event_id, document_id, blob_name, topic, subject, event_type, event_time, status)
               values (%s, %s, %s, %s, %s, %s, %s, 'processing') on conflict (event_id) do nothing""",
            (event_id, document_id, blob_name, str(getattr(event, "topic", "")), str(getattr(event, "subject", "")),
             str(getattr(event, "event_type", "")), getattr(event, "event_time", None)),
        )
        inserted = conn.execute("select status from ignite_flow.event_deliveries where event_id = %s for update", (event_id,)).fetchone()
        if inserted["status"] == "completed":
            return False
        conn.execute(
            """insert into ignite_flow.extractions(document_id, template, doc_kind, amount, currency, doc_date,
                 counterparty, doc_number, via, rows, insights)
               values (%s, %s, %s, %s, %s, %s, %s, %s, 'ignite_api_eventgrid', %s, %s)
               on conflict(document_id) do update set template=excluded.template, rows=excluded.rows,
                 doc_kind=excluded.doc_kind, amount=excluded.amount, currency=excluded.currency, doc_date=excluded.doc_date,
                 counterparty=excluded.counterparty, doc_number=excluded.doc_number,
                 insights=excluded.insights, via=excluded.via""",
            (document_id, template, doc_kind, fields["amount"], fields["currency"], fields["doc_date"],
             fields["counterparty"], fields["doc_number"], Jsonb(rows), Jsonb({"source": "gmail", "blob_name": blob_name})),
        )
        conn.execute("update ignite_flow.documents set status='extracted', updated_at=now() where id=%s", (document_id,))
        conn.execute(
            """insert into ignite_flow.processing_stats(document_id, product, step, service, provider, model, status,
                 input_tokens, output_tokens, total_tokens, duration_ms, service_duration_ms)
               values (%s, 'autopilot', 'extract', 'ignite_api', %s, %s, 'ok', %s, %s, %s, 0, %s)""",
            (document_id, str(meta.get("llm_provider") or ""), str(meta.get("model_used") or ""),
             token_data.get("prompt_tokens"), token_data.get("completion_tokens"), token_data.get("total_tokens"),
             int(float(meta.get("duration_seconds") or 0) * 1000)),
        )
        conn.execute(
            """update ignite_flow.event_deliveries
               set status='completed', completed_at=coalesce(completed_at, now()), error=''
               where document_id=%s and status in ('failed', 'processing')""",
            (document_id,),
        )
        conn.execute(
            """update ignite_flow.documents set eventgrid_event_id=%s, service_metadata=service_metadata || %s,
                 updated_at=now() where id=%s""",
            (event_id, Jsonb({
                "event_grid": {"topic": str(getattr(event, "topic", "")), "topic_resource_id": os.getenv(EVENTGRID_TOPIC_ID_ENV, ""),
                               "subject": str(getattr(event, "subject", "")), "event_type": str(getattr(event, "event_type", "")),
                               "event_time": str(getattr(event, "event_time", "") or "")},
                "function": {"app": os.getenv("WEBSITE_SITE_NAME", ""), "resource_id": os.getenv(FUNCTION_RESOURCE_ID_ENV, ""),
                             "instance": os.getenv("WEBSITE_INSTANCE_ID", ""), "runtime": os.getenv("FUNCTIONS_EXTENSION_VERSION", ""),
                             "plan": "FlexConsumption", "memory_mb": 2048},
                "storage": {"account_url": _required(STORAGE_ACCOUNT_URL_ENV), "resource_id": os.getenv(STORAGE_RESOURCE_ID_ENV, ""),
                            "container": _required(RAW_CONTAINER_ENV), "blob_name": blob_name},
                "application_insights": {"resource_id": os.getenv(APPINSIGHTS_RESOURCE_ID_ENV, "")},
            }), document_id),
        )
        conn.execute(
            """insert into ignite_flow.service_resources(service_name, resource_id, region, sku, configuration)
               values ('payment_ingestion_function', %s, %s, 'FlexConsumption-2048MB', %s)
               on conflict(service_name) do update set resource_id=excluded.resource_id, region=excluded.region,
                 sku=excluded.sku, configuration=excluded.configuration, updated_at=now()""",
            (os.getenv(FUNCTION_RESOURCE_ID_ENV, ""), os.getenv(AZURE_REGION_ENV, ""),
             Jsonb({"runtime": "python", "runtime_version": "3.11",
                   "plan": "FlexConsumption", "memory_mb": 2048, "event_source": str(getattr(event, "topic", "")),
                   "storage_account_url": _required(STORAGE_ACCOUNT_URL_ENV), "raw_container": _required(RAW_CONTAINER_ENV)})),
        )
        service_resources = [
            (
                "payment_blob_storage",
                os.getenv(STORAGE_RESOURCE_ID_ENV, ""),
                os.getenv(AZURE_REGION_ENV, ""),
                "StorageV2-Standard_LRS",
                Jsonb({
                    "account_url": _required(STORAGE_ACCOUNT_URL_ENV),
                    "raw_container": _required(RAW_CONTAINER_ENV),
                    "public_access": False,
                }),
            ),
            (
                "payment_event_grid",
                os.getenv(EVENTGRID_TOPIC_ID_ENV, ""),
                os.getenv(AZURE_REGION_ENV, ""),
                "SystemTopic",
                Jsonb({
                    "event_type": "Microsoft.Storage.BlobCreated",
                    "dead_letter_container": "eventgrid-dead-letter",
                }),
            ),
            (
                "payment_application_insights",
                os.getenv(APPINSIGHTS_RESOURCE_ID_ENV, ""),
                os.getenv(AZURE_REGION_ENV, ""),
                "web",
                Jsonb({"purpose": "payment_ingestion_function_telemetry"}),
            ),
        ]
        with conn.cursor() as cursor:
            cursor.executemany(
                """insert into ignite_flow.service_resources(service_name, resource_id, region, sku, configuration)
                   values (%s, %s, %s, %s, %s)
                   on conflict(service_name) do update set resource_id=excluded.resource_id, region=excluded.region,
                     sku=excluded.sku, configuration=excluded.configuration, updated_at=now()""",
                service_resources,
            )
    return True


def _template_config() -> dict:
    """Read the packaged template configuration."""
    config_path = Path(__file__).with_name("function_config.json")
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Function template configuration is unavailable: %s", exc)
        raise RuntimeError("Function template configuration is unavailable") from exc


def _document_kind(template: str) -> str:
    """Map an Ignite API template to the configured payment-flow document kind."""
    return str(_template_config().get("template_kinds", {}).get(template, "otro"))


def _template_for_file_name(file_name: str) -> str:
    """Resolve the Ignite API template from configured attachment-name hints."""
    hints = _template_config().get("template_hints", {})
    if not isinstance(hints, dict):
        raise RuntimeError("Function template hints are invalid")
    return template_for_file_name(file_name, hints)


def _event_completed(event_id: str) -> bool:
    """Return whether Neon already committed this Event Grid delivery."""
    with psycopg.connect(_required(DATABASE_URL_ENV), row_factory=dict_row) as conn:
        row = conn.execute("select status from ignite_flow.event_deliveries where event_id=%s", (event_id,)).fetchone()
    return bool(row and row["status"] == "completed")


def _document_file_name(metadata: dict[str, str]) -> str:
    """Read the original attachment name from Neon, keeping non-ASCII names out of Blob metadata headers."""
    document_id = metadata.get("document_id", "")
    sha256 = metadata.get("sha256", "")
    with psycopg.connect(_required(DATABASE_URL_ENV), row_factory=dict_row) as conn:
        row = conn.execute(
            "select file_name from ignite_flow.documents where id=%s and sha256=%s",
            (document_id, sha256),
        ).fetchone()
    if not row or not row["file_name"]:
        raise ValueError("Blob metadata does not match a registered Neon document")
    return str(row["file_name"])


def _record_started(event: func.EventGridEvent, blob_name: str, metadata: dict[str, str]) -> bool:
    """Record a durable Event Grid delivery before expensive extraction begins."""
    document_id = metadata.get("document_id", "")
    sha256 = metadata.get("sha256", "")
    if not document_id or len(sha256) != 64:
        raise ValueError("Blob metadata does not identify a valid Neon document")
    with psycopg.connect(_required(DATABASE_URL_ENV), row_factory=dict_row) as conn:
        document = conn.execute(
            "select status from ignite_flow.documents where id=%s and sha256=%s for update",
            (document_id, sha256),
        ).fetchone()
        if not document:
            raise ValueError("Blob metadata does not match a registered Neon document")
        started = conn.execute(
            """insert into ignite_flow.event_deliveries(event_id, document_id, blob_name, topic, subject, event_type, event_time, status)
               values (%s, %s, %s, %s, %s, %s, %s, 'processing')
               on conflict(event_id) do update set status='processing', attempt=ignite_flow.event_deliveries.attempt + 1,
                 error='', blob_name=excluded.blob_name, received_at=now()
               where ignite_flow.event_deliveries.status in ('failed', 'processing')
                 and ignite_flow.event_deliveries.received_at < now() - (%s * interval '1 second')
               returning status""",
            (event.id, document_id, blob_name, str(getattr(event, "topic", "")), str(getattr(event, "subject", "")),
             str(getattr(event, "event_type", "")), getattr(event, "event_time", None), int(_required(EVENT_RETRY_SECONDS_ENV))),
        ).fetchone()
        if not started:
            return False
        sibling = conn.execute(
            """select 1 from ignite_flow.event_deliveries
               where document_id=%s and event_id<>%s and status in ('failed', 'processing')
                 and attempt < %s limit 1""",
            (document_id, event.id, int(_required(RECOVERY_MAX_ATTEMPTS_ENV))),
        ).fetchone() is not None
        if not should_start_document_processing(str(document["status"]), sibling):
            conn.execute(
                """update ignite_flow.event_deliveries
                   set status='completed', completed_at=coalesce(completed_at, now()), error=''
                   where event_id=%s and status<>'completed'""",
                (event.id,),
            )
            if document["status"] in {"extracted", "reconciled"}:
                conn.execute(
                    """update ignite_flow.event_deliveries
                       set status='completed', completed_at=coalesce(completed_at, now()), error=''
                       where document_id=%s and status in ('failed', 'processing')""",
                    (document_id,),
                )
            return False
        return True


def _claim_recovery_document(event_id: str, metadata: dict[str, str]) -> bool:
    """Skip recovery when this document is already extracted or another delivery owns it."""
    document_id = metadata.get("document_id", "")
    sha256 = metadata.get("sha256", "")
    with psycopg.connect(_required(DATABASE_URL_ENV), row_factory=dict_row) as conn:
        document = conn.execute(
            "select status from ignite_flow.documents where id=%s and sha256=%s for update",
            (document_id, sha256),
        ).fetchone()
        if not document:
            raise ValueError("Blob metadata does not match a registered Neon document")
        sibling = conn.execute(
            """select 1 from ignite_flow.event_deliveries
               where document_id=%s and event_id<>%s and status='processing' limit 1""",
            (document_id, event_id),
        ).fetchone() is not None
        if should_start_document_processing(str(document["status"]), sibling):
            return True
        conn.execute(
            """update ignite_flow.event_deliveries
               set status='completed', completed_at=coalesce(completed_at, now()), error=''
               where document_id=%s and status in ('failed', 'processing')""",
            (document_id,),
        )
        return False


def _record_failure(event_id: str, error: str, *, terminal: bool = False) -> None:
    """Record a failed delivery for retry or manual review."""
    with psycopg.connect(_required(DATABASE_URL_ENV)) as conn:
        conn.execute(
            """update ignite_flow.event_deliveries set status=%s, error=%s where event_id=%s and status <> 'completed'""",
            ("dead_lettered" if terminal else "failed", error[:1000], event_id),
        )


def _claim_recovery_batch() -> list[dict]:
    """Claim stale Event Grid rows for one recovery-timer pass."""
    maximum = int(_required(RECOVERY_MAX_ATTEMPTS_ENV))
    with psycopg.connect(_required(DATABASE_URL_ENV), row_factory=dict_row) as conn:
        rows = conn.execute(
            """with candidates as (
                   select distinct on (document_id) event_id, document_id
                   from ignite_flow.event_deliveries
                   where status in ('failed', 'processing') and attempt < %s
                     and received_at < now() - (%s * interval '1 second')
                   order by document_id, received_at, event_id
               ), due as (
                   select e.event_id from ignite_flow.event_deliveries e
                   join candidates c on c.event_id=e.event_id
                   order by e.received_at limit 10 for update of e skip locked
               )
               update ignite_flow.event_deliveries e set status='processing', attempt=e.attempt + 1, error='', received_at=now()
               from due where e.event_id=due.event_id
               returning e.event_id, e.document_id::text, e.blob_name, e.topic, e.subject, e.event_type, e.event_time""",
            (maximum, int(_required(EVENT_RETRY_SECONDS_ENV))),
        ).fetchall()
        for row in rows:
            conn.execute(
                """update ignite_flow.event_deliveries
                   set status='completed', completed_at=coalesce(completed_at, now()), error=''
                   where document_id=%s and event_id<>%s and status in ('failed', 'processing')""",
                (row["document_id"], row["event_id"]),
            )
    return rows


def _mark_exhausted_events() -> None:
    """Move exhausted recovery records to the Neon dead-letter state for review."""
    maximum = int(_required(RECOVERY_MAX_ATTEMPTS_ENV))
    with psycopg.connect(_required(DATABASE_URL_ENV)) as conn:
        conn.execute(
            """update ignite_flow.event_deliveries set status='dead_lettered'
               where status in ('failed', 'processing') and attempt >= %s
                 and received_at < now() - (%s * interval '1 second')""",
            (maximum, int(_required(EVENT_RETRY_SECONDS_ENV))),
        )


@app.event_grid_trigger(arg_name="event")
def process_blob_created(event: func.EventGridEvent) -> None:
    """Extract one validated Gmail attachment after its BlobCreated event."""
    event_id, blob_name, container = _event_parts(event)
    if _event_completed(event_id):
        logger.info("Blob event %s was already completed", event_id)
        return
    try:
        content, metadata = _download_blob(blob_name, container)
        actual_sha256 = hashlib.sha256(content).hexdigest()
        if actual_sha256 != metadata.get("sha256"):
            raise ValueError("Blob content hash does not match its metadata")
        if not _record_started(event, blob_name, metadata):
            logger.info("Blob event %s is already completed or being processed", event_id)
            return
        file_name = _document_file_name(metadata)
        template = _template_for_file_name(file_name)
        result = _extract(content, file_name, template)
        completed = _persist(event, blob_name, metadata, result)
        logger.info("Blob event %s processed=%s bytes=%d", event_id, completed, len(content))
    except UnknownAttachmentTemplate as exc:
        logger.warning("Blob event %s needs manual template review", event_id)
        _record_failure(event_id, str(exc), terminal=True)
    except Exception as exc:
        logger.exception("Blob event %s failed", event_id)
        try:
            _record_failure(event_id, f"{type(exc).__name__}: {exc}")
        except Exception as record_exc:
            logger.error("Failed event %s could not be recorded in Neon (%s)", event_id, type(record_exc).__name__)
        raise


# Flex Consumption uses UTC. Match the six Lima reconciliation windows (UTC-5).
@app.timer_trigger(schedule="0 0 0,5,8,13,17,21 * * *", arg_name="timer", use_monitor=True)
def recover_stalled_events(timer: func.TimerRequest) -> None:
    """Retry stale failed Event Grid deliveries from their durable Blob references."""
    del timer
    rows = _claim_recovery_batch()
    for row in rows:
        try:
            content, metadata = _download_blob(row["blob_name"], _required(RAW_CONTAINER_ENV))
            if hashlib.sha256(content).hexdigest() != metadata.get("sha256"):
                raise ValueError("Blob content hash differs from its stored metadata")
            if not _claim_recovery_document(row["event_id"], metadata):
                continue
            file_name = _document_file_name(metadata)
            template = _template_for_file_name(file_name)
            result = _extract(content, file_name, template)
            event_data = SimpleNamespace(
                id=row["event_id"], topic=row["topic"], subject=row["subject"],
                event_type=row["event_type"], event_time=row["event_time"],
            )
            _persist(event_data, row["blob_name"], metadata, result)
        except UnknownAttachmentTemplate as exc:
            logger.warning("Recovery event %s needs manual template review", row["event_id"])
            _record_failure(row["event_id"], str(exc), terminal=True)
        except Exception as exc:
            logger.exception("Recovery of event %s failed", row["event_id"])
            try:
                _record_failure(row["event_id"], f"{type(exc).__name__}: {exc}")
            except Exception as record_exc:
                logger.error("Recovery error for event %s could not be recorded (%s)", row["event_id"], type(record_exc).__name__)
    _mark_exhausted_events()
