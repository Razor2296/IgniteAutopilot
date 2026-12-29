"""Documents MCP server: Ignite API extraction, payment reconciliation, contracts and images.

Every file is classified (Gemini, or the file name when Gemini is unavailable), extracted
with the matching Ignite API template and kept in a ledger (`<data>/documents/ledger.json`,
keyed by file hash, so a file is never extracted twice). Invoices are reconciled against
bank statements, payment receipts or payment spreadsheets into an Excel report. Contracts
go to a registry with their end and notice dates; `contracts_due` warns before they expire.
`process_inbox` does all of it on its own for every new file dropped in the inbox folder
(the engine runs it as a watcher and emails what it did).
"""

import asyncio
import time

from mcp.server.mcpserver.exceptions import ToolError

from backend.tools import memory
from mcp_servers.business import documents, ignite_search
from mcp_servers.business.conciliacion_pagos import tools as payments

logger = documents.logger
server = documents.server

INBOX_PROCESSES = (payments,)
"""Run each matching process once after extracting all files in a pass."""


@server.tool(annotations=documents.REVERSIBLE_WRITE)
async def process_inbox(max_files: int = documents.INBOX_BATCH) -> str:
    """Process new files in the inbox folder on its own: classify, extract, register contracts, describe images, reconcile.

    Returns what was done ('' when the inbox has nothing new); the engine runs it as a watcher.
    """
    inbox = documents.autopilot_folder(documents.INBOX_DIR_ENV, "Entrada")
    ledger = documents.load_ledger()
    known = {sha for sha, entry in ledger["documents"].items() if not entry.get("template") or entry.get("rows")}
    candidates = sorted((p for p in inbox.rglob("*") if p.is_file() and p.suffix.lower() in documents.SUPPORTED_SUFFIXES and not p.name.startswith("~$")),
                        key=lambda p: p.stat().st_mtime)
    new_files = [p for p in candidates if documents.file_hash(p) not in known][: max(1, min(max_files, 20))]
    if not new_files:
        return ""
    lines, pending = [], {}
    for path in new_files:
        started = time.monotonic()
        try:
            entry = await documents.process_file(path, "auto", ledger)
        except ToolError as exc:
            logger.warning("Inbox file %s not processed: %s", path.name, exc)
            lines.append(f"✖ {path.name}: {exc}")
            continue
        known.add(entry["sha"])
        elapsed = time.monotonic() - started
        if entry["type"] in ("contrato", "contrato_laboral"):
            registry = documents.load_contracts()
            registry["contracts"][entry["sha"]] = {**documents.contract_record(entry, path), "alerted": []}
            documents.save_contracts(registry)
            lines.append(f"📄 {path.name}: contract registered — {documents.contract_line(registry['contracts'][entry['sha']])}")
        elif (process := next((item for item in INBOX_PROCESSES if item.handles_inbox(entry)), None)):
            pending[process] = None
            lines.append(process.inbox_summary(path, entry, elapsed))
        elif entry["type"] == "imagen":
            lines.append(f"🖼 {path.name}: {entry['summary'][:300]}")
        else:
            lines.append(f"• {path.name}: {entry['type']} · {entry['summary'] or 'saved'}")
    for process in pending:
        lines.append("\n" + await process.finish_inbox())
    remaining = sum(documents.file_hash(path) not in known for path in candidates)
    if remaining:
        lines.append(f"\n{remaining} file(s) left for the next pass.")
    return f"Processed {len(new_files)} file(s) from {inbox}:\n" + "\n".join(lines)


@server.tool(annotations=documents.READ)
async def search_ignite_rag(query: str, limit: int = 5) -> str:
    """Semantic search over Ignite API's RAG (every document Ignite API processed, from Autopilot, Ignite Chat or any client)."""
    try:
        vector = memory.to_pgvector((await memory.embed([query], task_type="RETRIEVAL_QUERY"))[0])
    except (RuntimeError, ValueError, IndexError) as exc:
        raise ToolError(f"No pude preparar la búsqueda (Gemini): {exc}") from exc
    hits = await asyncio.to_thread(ignite_search.search, vector, max(1, min(limit, 20)))
    if not hits:
        return "El RAG de Ignite API no tiene documentos todavía."
    return "\n".join(
        f"• {h['file_name']} (ignite_extraction_id={h['id']}, {h['template_used']}, "
        f"{h['created_at']:%d/%m/%Y}, similitud {h['score']:.2f}): {h['content'][:400]}" for h in hits
    )


if __name__ == "__main__":
    server.run()
