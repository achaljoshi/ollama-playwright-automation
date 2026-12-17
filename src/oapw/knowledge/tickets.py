"""Jira tickets and Confluence pages: kept whole as Markdown, indexed as section chunks.

Every ticket and page fetched is saved in full (as Markdown, secrets removed) in a small local SQLite
file next to the vector store, so chunking can change later without fetching everything again
(``rechunk``). What is indexed depends on ``rag.chunk_tickets``:

* on  — chunks of about ``rag.chunk_tokens`` tokens that never cross a section, each starting with
  the ticket's or page's header (key, title, type, status…) and its ``Section: A > B`` path. The first
  chunk keeps the old ID (``jira:ABC-1``, ``confluence:123``), later ones add ``#2``, ``#3``…;
* off — one entry per ticket or page, cut at the old limits (2,000 / 4,000 characters).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oapw.knowledge import rag_config
from oapw.knowledge.documents import chunk_markdown
from oapw.knowledge.text_prep import redact_secrets

KEY_FIELD = {"jira": "jira_key", "confluence": "confluence_id"}
LEGACY_LIMIT = {"jira": 2000, "confluence": 4000}
CHARS_PER_TOKEN = 4


@dataclass
class Record:
    id: str                       # jira:ABC-1 / confluence:123
    source: str                   # jira / confluence
    key: str                      # ABC-1 / 123
    header: str                   # the lines every chunk starts with
    body: str                     # the whole ticket or page as Markdown
    metadata: dict[str, Any] = field(default_factory=dict)
    legacy_body: str = ""         # the flat text the single-entry layout used


def jira_record(ticket: Any) -> Record:
    head = [f"JIRA {ticket.key}: {ticket.summary}",
            f"Type: {ticket.issue_type}  Status: {ticket.status}  Priority: {ticket.priority}"]
    if ticket.components:
        head.append(f"Components: {', '.join(ticket.components)}")
    if ticket.labels:
        head.append(f"Labels: {', '.join(ticket.labels)}")
    body = getattr(ticket, "description_md", "") or ticket.description or ""
    legacy = ""
    if ticket.description:
        legacy += f"\nDescription:\n{ticket.description[:LEGACY_LIMIT['jira']]}"
    if ticket.acceptance_criteria:
        legacy += f"\nAcceptance Criteria:\n{ticket.acceptance_criteria}"
    meta = {"source": "jira", "jira_id": ticket.key, "jira_key": ticket.key,
            "title": f"JIRA {ticket.key}: {ticket.summary}", "url": ticket.url, "status": ticket.status,
            "issue_type": ticket.issue_type, "components": ",".join(ticket.components),
            "labels": ",".join(ticket.labels)}
    if getattr(ticket, "updated", ""):
        meta["last_modified"] = ticket.updated
    return Record(f"jira:{ticket.key}", "jira", ticket.key, "\n".join(head), body, meta, legacy)


def confluence_record(page: Any, weight: float = 1.0) -> Record:
    import html
    title = html.unescape(page.title or "")
    page.title = title
    head = f"# {title}"
    body = getattr(page, "body_md", "") or page.body or ""
    meta = {"source": "confluence", "confluence_id": page.id, "title": page.title, "url": page.url,
            "space_key": page.space_key, "version": page.version, "last_modified": page.last_modified,
            "author": page.author, "labels": ",".join(page.labels), "weight": str(round(weight, 3))}
    return Record(f"confluence:{page.id}", "confluence", page.id, head, body, meta,
                  "\n\n" + (page.body or "")[:LEGACY_LIMIT["confluence"]])


def entries(record: Record, cfg: rag_config.RagConfig | None = None) -> list[dict[str, Any]]:
    """The vector-store entries for one ticket or page."""
    cfg = cfg or rag_config.get()
    clean = redact_secrets if cfg.redact_secrets else (lambda t: t)
    if record.source == "confluence" and not record.body.strip():
        return []                     # a folder page: a title and nothing else is noise, not knowledge
    meta_clean = {k: (clean(v) if isinstance(v, str) else v) for k, v in record.metadata.items()}
    if not cfg.chunk_tickets:
        text = clean(f"{record.header}{record.legacy_body}")
        return [{"id": record.id, "text": text, "metadata": meta_clean}]
    size = max(400, cfg.chunk_tokens * CHARS_PER_TOKEN - len(record.header) - 2)
    overlap = int(size * cfg.chunk_overlap)
    pieces = chunk_markdown(clean(record.body), size, overlap) if record.body.strip() else []
    pieces = pieces or [""]
    out = []
    for n, piece in enumerate(pieces, 1):
        meta = {**meta_clean, "chunk": n, "chunks": len(pieces), "parent": record.id}
        out.append({"id": record.id if n == 1 else f"{record.id}#{n}",
                    "text": clean(record.header) + ("\n\n" + piece if piece else ""), "metadata": meta})
    return out


def redacted(record: Record) -> Record:
    """The record with secrets removed everywhere — body, header, legacy text and metadata.

    Metadata carries titles and URLs, so a secret pasted into a ticket summary
    would otherwise survive in metadata and in the saved raw copy.
    """
    metadata = {k: (redact_secrets(v) if isinstance(v, str) else v) for k, v in record.metadata.items()}
    return Record(record.id, record.source, record.key, redact_secrets(record.header), redact_secrets(record.body),
                  metadata, redact_secrets(record.legacy_body))


# ── The local copy of every ticket and page ───────────────────────────────────

def _db_path() -> Path:
    from oapw.core.config import get_config
    path = Path(get_config().data_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path / "kb_raw.sqlite3"


def _connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path or _db_path()))
    conn.execute("""CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY, source TEXT, key TEXT, header TEXT, body TEXT, legacy TEXT, metadata TEXT)""")
    return conn


def save(records: list[Record], path: Path | None = None) -> None:
    with _connect(path) as conn:
        conn.executemany("INSERT OR REPLACE INTO records VALUES (?,?,?,?,?,?,?)",
                         [(r.id, r.source, r.key, r.header, r.body, r.legacy_body, json.dumps(r.metadata))
                          for r in records])


def load(source: str | None = None, path: Path | None = None) -> Iterator[Record]:
    with _connect(path) as conn:
        query = "SELECT id, source, key, header, body, legacy, metadata FROM records"
        rows = conn.execute(query + (" WHERE source = ?" if source else "") + " ORDER BY id",
                            (source,) if source else ()).fetchall()
    for i, s, k, h, b, lg, m in rows:
        yield Record(i, s, k, h, b, json.loads(m or "{}"), lg)


def get_record(record_id: str, path: Path | None = None) -> Record | None:
    with _connect(path) as conn:
        row = conn.execute("SELECT id, source, key, header, body, legacy, metadata FROM records WHERE id = ?",
                           (record_id,)).fetchone()
    if not row:
        return None
    i, s, k, h, b, lg, m = row
    return Record(i, s, k, h, b, json.loads(m or "{}"), lg)


def delete_records(record_ids: list[str], path: Path | None = None) -> int:
    """Drop saved copies of records deleted at the source (they must not resurface on rechunk)."""
    if not record_ids:
        return 0
    with _connect(path) as conn:
        cur = conn.executemany("DELETE FROM records WHERE id = ?", [(i,) for i in record_ids])
        return int(cur.rowcount or 0)


def reconcile(store: Any, source: str, live_keys: set[str], *, connector_id: str = "",
              include_unstamped: bool = False, path: Path | None = None) -> int:
    """Remove entries whose ticket/page no longer exists at the source. Returns entries removed.

    Call only with a *complete* live-key set from a finished, error-free listing:
    an empty set is treated as a listing accident and deletes nothing. Entries
    stamped with ``connector_id`` are in scope; unstamped legacy entries join the
    scope only when ``include_unstamped`` (the caller knows this connector is the
    sole owner of the source). Deletion covers the vector store, the keyword
    index and the saved raw copies, so a later rechunk cannot resurrect them.
    """
    if not live_keys:
        return 0
    col = store._get_collection()
    got = col.get(where={"source": source}, include=["metadatas"])
    key_field = KEY_FIELD[source]
    stale_ids: list[str] = []
    stale_keys: set[str] = set()
    for doc_id, meta in zip(got.get("ids") or [], got.get("metadatas") or [], strict=False):
        meta = meta or {}
        owner = str(meta.get("connector") or "")
        if connector_id and owner != connector_id and not (include_unstamped and not owner):
            continue
        key = str(meta.get(key_field) or "")
        if key and key not in live_keys:
            stale_ids.append(doc_id)
            stale_keys.add(key)
    if stale_ids:
        store.delete_ids(stale_ids)
    if stale_keys:
        delete_records([f"{source}:{k}" for k in sorted(stale_keys)], path=path)
    return len(stale_ids)


def count(path: Path | None = None) -> dict[str, int]:
    with _connect(path) as conn:
        return dict(conn.execute("SELECT source, COUNT(*) FROM records GROUP BY source").fetchall())


def ticket_text(key: str, store: Any = None) -> str:
    """The whole ticket: from the local copy, else the knowledge base's entries put back together."""
    record = get_record(f"jira:{key}")
    if record is not None:
        return f"{record.header}\n\n{record.body}".strip()
    if store is None:
        from oapw.knowledge.vector_store import get_knowledge_store
        store = get_knowledge_store()
    got = store._get_collection().get(where={"jira_key": key}, include=["documents", "metadatas"])
    parts = sorted(zip(got.get("metadatas") or [], got.get("documents") or [], strict=False),
                   key=lambda p: int((p[0] or {}).get("chunk", 1) or 1))
    return "\n\n".join(d or "" for _, d in parts)


async def index(store: Any, records: list[Record], cfg: rag_config.RagConfig | None = None,
                keep_copy: bool = True) -> int:
    """Save the records and replace their entries in the knowledge base. Returns entries written."""
    cfg = cfg or rag_config.get()
    if cfg.redact_secrets:
        records = [redacted(r) for r in records]
    if keep_copy:
        save(records)
    docs: list[dict[str, Any]] = []
    for r in records:
        docs += entries(r, cfg)
    new_ids = {d["id"] for d in docs}
    col = store._get_collection()
    for source in {r.source for r in records}:
        keys = [r.key for r in records if r.source == source]
        old = col.get(where={KEY_FIELD[source]: {"$in": keys}}, include=[])["ids"]
        stale = [i for i in old if i not in new_ids]
        if stale:
            store.delete_ids(stale)
    await store.add_batch(docs)
    return len(docs)


def scrub_raw_store(path: Path | None = None) -> int:
    """Rewrite every saved copy with secrets removed. Returns records scrubbed.

    For knowledge bases built before redaction covered metadata and every
    path: run once (rechunk does it too) and the raw store no longer holds
    unredacted secrets for later rechunks to resurrect.
    """
    records = [redacted(r) for r in load(path=path)]
    if records:
        save(records, path=path)
    return len(records)


async def rechunk(store: Any, cfg: rag_config.RagConfig | None = None, sources: tuple[str, ...] = ("jira", "confluence"),
                  log: Any = None, page: int = 200) -> int:
    """Index every saved ticket and page again with the current settings (no fetching)."""
    cfg = cfg or rag_config.get()
    if cfg.redact_secrets:
        scrub_raw_store()
    total = 0
    for source in sources:
        batch: list[Record] = []
        for r in load(source):
            batch.append(r)
            if len(batch) >= page:
                total += await index(store, batch, cfg, keep_copy=False)
                batch = []
                if log:
                    log(f"  {source}: {total} entries")
        if batch:
            total += await index(store, batch, cfg, keep_copy=False)
        # Entries whose saved copy is gone are ghosts of deleted tickets/pages: remove them
        # instead of letting them outlive every rechunk.
        live = {r.key for r in load(source)}
        removed = reconcile(store, source, live, include_unstamped=True)
        if removed and log:
            log(f"  {source}: removed {removed} entries with no saved copy")
    return total
