"""Memory MCP server: long-term memory and document index on Neon (pgvector)."""

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from backend.core.tuning import tuning
from backend.tools.memory import MemoryStore
from mcp_servers.shared.common import confine, setup_server_logging

logger = setup_server_logging("memory")

READ = ToolAnnotations(read_only_hint=True)
"""Annotation of tools that only read."""

WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
"""Adding memories is additive (policy: auto)."""

INDEXABLE_SUFFIXES = {".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".yaml", ".yml", ".html", ".css", ".sql", ".ps1", ".bat", ".ini", ".toml", ".log"}
"""Text formats index_document accepts."""

MAX_INDEX_BYTES = tuning("memory_server", "max_index_bytes")
"""Largest file index_document accepts."""

server = MCPServer("memory", instructions="Long-term memory: remember notes, recall past work, index documents.")
store = MemoryStore()


@server.tool(annotations=WRITE)
async def remember(note: str, title: str = "") -> str:
    """Store a note in long-term memory (preferences, facts, decisions)."""
    try:
        chunks = await store.remember("note", note, title=title or note[:60], source="agent")
    except (RuntimeError, ValueError) as exc:
        logger.warning("remember failed: %s", exc)
        return f"Not remembered: {exc}"
    return f"Remembered ({chunks} chunk(s))." if chunks else "Memory is disabled (no Neon URL or AUTOPILOT_RAG_ENABLED=false)."


@server.tool(annotations=READ)
async def recall(query: str, limit: int = 6, kind: str = "") -> str:
    """Search long-term memory; kind can be conversation, document, activity or note."""
    try:
        hits = await store.search(query, limit=max(1, min(limit, 20)), kind=kind or None)
    except RuntimeError as exc:
        logger.warning("recall failed: %s", exc)
        return f"Recall failed: {exc}"
    if not hits:
        return "No memories found."
    return "\n\n".join(f"[{h['kind']} · {h['created_at'][:10]} · score {h['score']}] {h['title']}\n{h['content'][:800]}" for h in hits)


@server.tool(annotations=WRITE)
async def index_document(path: str) -> str:
    """Index a text document from the workspace so it can be recalled later."""
    target = confine(path)
    if target.suffix.lower() not in INDEXABLE_SUFFIXES:
        return f"Unsupported type {target.suffix}; text formats only: {', '.join(sorted(INDEXABLE_SUFFIXES))}"
    try:
        if target.stat().st_size > MAX_INDEX_BYTES:
            return f"{target.name} is larger than {MAX_INDEX_BYTES // (1024 * 1024)} MB"
        text = Path(target).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("index_document cannot read %s: %s", target, exc)
        return f"Cannot read {target.name}: {exc}"
    try:
        chunks = await store.remember("document", text, title=target.name, source=str(target))
    except (RuntimeError, ValueError) as exc:
        logger.warning("index_document %s failed: %s", target, exc)
        return f"Not indexed: {exc}"
    logger.info("index_document %s -> %d chunks", target, chunks)
    return f"Indexed {target.name} ({chunks} chunk(s))."


if __name__ == "__main__":
    server.run()
