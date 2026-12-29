"""Ignite API `extracted_info` shapes flattened into plain rows (shared by the documents server and the watcher)."""

import logging

from backend.integrations.ignite_rows import field_value, normalize_rows

logger = logging.getLogger(__name__)


def test_normalize_rows_shapes():
    """row_N maps (ordered), lists of maps, `fields` and raw values are all flattened."""
    rows = normalize_rows([{"row_2": {"A": {"value": "2"}}, "row_10": {"A": "10"}, "row_1": {"A": {"value": "1"}}}])
    assert [r["A"] for r in rows] == ["1", "2", "10"]
    assert normalize_rows({"fields": {"B": {"value": "x"}}}) == [{"B": "x"}]
    assert normalize_rows({}) == []
    assert normalize_rows(None) == []


def test_field_value_reads_value_or_valor():
    """`value` wins, `valor` is the Spanish fallback, plain values pass through."""
    assert field_value({"value": "1", "confidence": 90}) == "1"
    assert field_value({"valor": "2"}) == "2"
    assert field_value("3") == "3"
    logger.info("field values read")
