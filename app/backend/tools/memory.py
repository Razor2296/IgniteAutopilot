"""Long-term memory on Neon: pgvector table `autopilot.memories` + Gemini embeddings.

Stores conversation summaries, indexed documents and activity so the agent can
recall them. Isolated in schema `autopilot` (Ignite Chat uses `chat`, Ignite API `ignite`).

Database calls use synchronous psycopg inside `asyncio.to_thread`: async psycopg cannot
run on Windows' Proactor loop, which the MCP stdio transport requires.
"""

import asyncio
import json
import math
from typing import Any

import httpx
import psycopg

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.settings import GEMINI_KEY_ENV, database_url, get_secret, get_settings
from backend.tools.guardrails import redact_for_memory

logger = get_logger("memory")

GEMINI_EMBED_URL = module_value("memory", "gemini_embed_url")
"""Gemini batch embedding endpoint (key travels in the x-goog-api-key header, never the URL)."""

EMBED_BATCH_SIZE = module_value("memory", "embed_batch_size")
"""Max texts per Gemini batch request."""

EMBED_TIMEOUT_SECONDS = module_value("memory", "embed_timeout_seconds")
"""HTTP timeout of one embedding request."""

CHUNK_CHARS = module_value("memory", "chunk_chars")
"""Target chunk size when storing long content."""

CHUNK_OVERLAP = module_value("memory", "chunk_overlap")
"""Characters shared by consecutive chunks."""

DB_CONNECT_TIMEOUT_SECONDS = module_value("memory", "db_connect_timeout_seconds")
"""Neon connection timeout (cold start included)."""

SEARCH_PATH = "autopilot,public,extensions"
"""Search path so pgvector's type and operators resolve wherever the extension lives."""

MEMORY_KINDS = tuple(module_value("memory", "memory_kinds"))
"""Allowed values of `memories.kind`."""


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping chunks, preferring line boundaries."""
    text = (text or "").strip()
    if len(text) <= size:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        cut = text.rfind("\n", start + size // 2, end)
        if cut > start and end < len(text):
            end = cut
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [chunk for chunk in chunks if chunk]


def normalize(vector: list[float]) -> list[float]:
    """Return the L2-normalized vector (Gemini truncated dims are not normalized)."""
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def to_pgvector(vector: list[float]) -> str:
    """Format a vector as a pgvector literal."""
    return "[" + ",".join(f"{value:.7f}" for value in vector) + "]"


async def embed(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    """Embed texts with Gemini; raises RuntimeError when the key or the call fails."""
    settings = get_settings()
    key = get_secret(GEMINI_KEY_ENV)
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    url = GEMINI_EMBED_URL.format(model=settings.embedding_model)
    vectors: list[list[float]] = []
    async with httpx.AsyncClient(timeout=EMBED_TIMEOUT_SECONDS) as client:
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[start:start + EMBED_BATCH_SIZE]
            body = {"requests": [{
                "model": f"models/{settings.embedding_model}",
                "content": {"parts": [{"text": text}]},
                "taskType": task_type,
                "outputDimensionality": settings.embedding_dim,
            } for text in batch]}
            try:
                response = await client.post(url, json=body, headers={"x-goog-api-key": key})
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                logger.error("Gemini embedding failed: %s", exc)
                raise RuntimeError(f"embedding failed: {exc}") from exc
            vectors.extend(normalize(item["values"]) for item in payload.get("embeddings", []))
    return vectors


def connect(url: str, read_only: bool = False) -> psycopg.Connection:
    """Open one autocommit Neon connection with the pgvector search path."""
    conn = psycopg.connect(url, autocommit=True, connect_timeout=DB_CONNECT_TIMEOUT_SECONDS)
    conn.execute("select set_config('search_path', %s, false)", (SEARCH_PATH,))
    if read_only:
        conn.execute("set default_transaction_read_only = on")
    return conn


class MemoryStore:
    """Access to `autopilot.memories` on Neon (async API, sync driver in threads)."""

    def __init__(self, url: str | None = None) -> None:
        """Use the configured Neon URL unless another is given (tests)."""
        self.url = url if url is not None else database_url()
        self.vector_type = "vector"
        self.ready = False
        self._setup_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """True when RAG is on and a database URL is available."""
        return bool(self.url) and get_settings().rag_enabled

    def _setup_sync(self, dim: int) -> str:
        """Create schema, extension, table and indexes; return the qualified vector type."""
        with connect(self.url) as conn:
            conn.execute("create schema if not exists autopilot")
            conn.execute("create extension if not exists vector")
            row = conn.execute(
                "select n.nspname from pg_extension e join pg_namespace n on n.oid = e.extnamespace where e.extname = 'vector'"
            ).fetchone()
            prefix = f"{row[0]}." if row else ""
            conn.execute(f"""
                create table if not exists autopilot.memories (
                    id          bigserial primary key,
                    created_at  timestamptz not null default now(),
                    kind        text not null,
                    source      text not null default '',
                    title       text not null default '',
                    content     text not null,
                    meta        jsonb not null default '{{}}'::jsonb,
                    embedding   {prefix}vector({dim})
                )""")
            conn.execute(f"create index if not exists memories_embedding_idx on autopilot.memories using hnsw (embedding {prefix}vector_cosine_ops)")
            conn.execute("create index if not exists memories_kind_idx on autopilot.memories (kind, created_at desc)")
        return f"{prefix}vector"

    async def ensure_schema(self) -> bool:
        """Prepare the table once; False when memory is disabled or Neon is unreachable."""
        if not self.enabled:
            logger.info("Memory disabled (rag_enabled=%s, url=%s)", get_settings().rag_enabled, bool(self.url))
            return False
        async with self._setup_lock:
            if self.ready:
                return True
            dim = get_settings().embedding_dim
            try:
                self.vector_type = await asyncio.to_thread(self._setup_sync, dim)
            except psycopg.Error as exc:
                logger.error("Memory schema setup failed: %s", exc)
                return False
            self.ready = True
            logger.info("Memory ready on Neon (vector type %s, dim %d)", self.vector_type, dim)
            return True

    def _insert_sync(self, rows: list[tuple]) -> None:
        """Insert memory rows in one round trip."""
        with connect(self.url) as conn, conn.cursor() as cur:
            cur.executemany(  # vector_type comes from pg_catalog; every value is a bound parameter
                f"insert into autopilot.memories (kind, source, title, content, meta, embedding) "  # noqa: S608
                f"values (%s, %s, %s, %s, %s::jsonb, %s::{self.vector_type})",
                rows,
            )

    async def remember(self, kind: str, content: str, title: str = "", source: str = "", meta: dict[str, Any] | None = None) -> int:
        """Chunk, embed and store content; returns the number of chunks written."""
        if kind not in MEMORY_KINDS:
            raise ValueError(f"kind must be one of {MEMORY_KINDS}")
        if not (self.ready or await self.ensure_schema()):
            return 0
        if get_settings().memory_redact_pii:
            content, title, meta = redact_for_memory(content, title, meta)
        chunks = chunk_text(content)
        if not chunks:
            return 0
        vectors = await embed(chunks)
        rows = [
            (kind, source, title, chunk, json.dumps({**(meta or {}), "chunk": index}, default=str), to_pgvector(vector))
            for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))
        ]
        try:
            await asyncio.to_thread(self._insert_sync, rows)
        except psycopg.Error as exc:
            logger.error("Memory insert failed (%s, %d chunks): %s", kind, len(rows), exc)
            raise RuntimeError(f"memory insert failed: {exc}") from exc
        logger.info("Remembered %d chunk(s) kind=%s source=%s", len(rows), kind, source[:80])
        return len(rows)

    def _search_sync(self, literal: str, limit: int, kind: str | None) -> list[tuple]:
        """Run the cosine search and return raw rows."""
        sql = (  # vector_type comes from pg_catalog; every value is a bound parameter
            f"select kind, source, title, content, created_at, 1 - (embedding <=> %s::{self.vector_type}) as score "  # noqa: S608
            f"from autopilot.memories {'where kind = %s ' if kind else ''}"
            f"order by embedding <=> %s::{self.vector_type} limit %s"
        )
        params = [literal, kind, literal, limit] if kind else [literal, literal, limit]
        with connect(self.url, read_only=True) as conn:
            return conn.execute(sql, params).fetchall()

    async def search(self, query: str, limit: int = 6, kind: str | None = None) -> list[dict[str, Any]]:
        """Return the closest memories to `query` (cosine), optionally filtered by kind."""
        if not (self.ready or await self.ensure_schema()):
            return []
        vector = (await embed([query], task_type="RETRIEVAL_QUERY"))[0]
        try:
            rows = await asyncio.to_thread(self._search_sync, to_pgvector(vector), limit, kind)
        except psycopg.Error as exc:
            logger.error("Memory search failed: %s", exc)
            raise RuntimeError(f"memory search failed: {exc}") from exc
        return [
            {"kind": r[0], "source": r[1], "title": r[2], "content": r[3], "created_at": r[4].isoformat(), "score": round(float(r[5]), 4)}
            for r in rows
        ]
