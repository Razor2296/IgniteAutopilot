"""PII guardrails before Neon memory: what is redacted, what is kept (amounts, dates, invoice numbers)."""

import logging

import pytest

from backend.tools import guardrails

logger = logging.getLogger(__name__)


@pytest.mark.parametrize(("text", "kind"), [
    ("mi celular es +51 958 607 192", "phone"),
    ("llámame al 958607192", "phone"),
    ("escríbeme a julian.curay@example.com", "email"),
    ("mi DNI es 45879632", "id"),
    ("tarjeta 4111 1111 1111 1111", "card"),
    ("clave sk-ant-api03-abcdefghijklmnopqrstu", "secret"),
    ("postgresql://user:pass@ep-x.neon.tech/db", "secret"),
])
def test_personal_data_is_redacted(text, kind):
    """Each kind of personal data is replaced by its label."""
    clean, counts = guardrails.redact(text)
    assert counts.get(kind) == 1 and guardrails.LABELS[kind] in clean


@pytest.mark.parametrize("text", [
    "Factura F001-4521 por S/ 1,770.00 del 03/10/2026",
    "Total 1500.00 + IGV 270.00, RUC 20601234567",
    "fecha 2026-11-04, appid 1941540, puerto 8765",
    "número de serie 4111 1111 1111 1112",
])
def test_business_data_is_kept(text):
    """Amounts, dates, RUC, ids and non-Luhn long numbers are not mistaken for personal data."""
    assert guardrails.redact(text) == (text, {})


def test_memory_redaction_covers_title_and_nested_meta():
    """Title, content and string values inside meta are redacted; numbers and keys are untouched."""
    content, title, meta = guardrails.redact_for_memory(
        "Agregué +51 958 607 192 al CV", "CV con 958607192", {"actions": [{"input": "julian@x.com", "duration_ms": 12345678}]},
    )
    assert "958" not in content and "958" not in title
    assert meta == {"actions": [{"input": "[REDACTED_EMAIL]", "duration_ms": 12345678}]}
