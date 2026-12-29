"""Read-only semantic search over the shared Ignite extraction index."""

import logging
from functools import cache

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.rows import dict_row

from backend.core.module_config import module_value
from backend.core.runtime import APP_DIR
from backend.core.settings import database_url

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = module_value("ignite_search", "connect_timeout_seconds")
"""Connection timeout for the shared search index."""


@cache
def queries() -> tuple[str, str, str]:
    """Load the dbt-owned existence check and vector query."""
    folder = APP_DIR / "dbt_objects" / "sql" / "comunes"
    return ((folder / "search_path.sql").read_text(encoding="utf-8"),
            (folder / "search_ignite_chunks_has_extractions.sql").read_text(encoding="utf-8"),
            (folder / "search_ignite_chunks.sql").read_text(encoding="utf-8"))


def search(vector: str, limit: int) -> list[dict]:
    """Search existing chunks without initializing any business schema."""
    try:
        url = database_url()
        if not url:
            raise RuntimeError("Missing database URL")
        session, exists, nearest = queries()
        with psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT_SECONDS, row_factory=dict_row) as conn:
            conn.read_only = True
            conn.execute(session)
            if not conn.execute(exists).fetchone()["ok"]:
                return []
            return conn.execute(nearest, (vector, vector, limit)).fetchall()
    except (RuntimeError, psycopg.Error, OSError) as exc:
        logger.error("Ignite search unavailable (%s)", type(exc).__name__)
        raise ToolError("Ignite search is unavailable.") from exc
