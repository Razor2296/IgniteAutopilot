"""Memory helpers: text chunking and pgvector formatting."""

import logging

import pytest

from backend.tools.memory import chunk_text, normalize, to_pgvector

logger = logging.getLogger(__name__)


def test_chunking_overlaps_and_covers_text():
    """Long text splits into overlapping chunks that cover the original."""
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
    chunks = chunk_text(text, size=500, overlap=100)
    assert len(chunks) > 5
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert chunks[0].startswith("line 0") and "line 199" in chunks[-1]
    assert chunk_text("") == [] and chunk_text("corto") == ["corto"]


def test_vector_helpers():
    """Vectors are L2-normalized and formatted as pgvector literals."""
    vector = normalize([3.0, 4.0])
    assert vector == pytest.approx([0.6, 0.8])
    assert to_pgvector([0.5, -1.0]) == "[0.5000000,-1.0000000]"
