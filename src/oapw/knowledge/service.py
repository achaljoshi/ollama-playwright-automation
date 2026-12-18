"""Knowledge-base operations for the web app and CLI: stats, search, browse, sync connectors, uploads."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any

Log = Callable[[str], None]


def _col():
    from oapw.knowledge.vector_store import get_knowledge_store
    return get_knowledge_store()._get_collection()


def stats() -> dict[str, Any]:
    """Document counts by source, Jira project, Confluence space, repository and learned status."""
    try:
        col = _col()
    except Exception as exc:
        return {"available": False, "error": str(exc), "total": 0}
    total = col.count()
    by_source: dict[str, int] = defaultdict(int)
    jira: dict[str, int] = defaultdict(int)
    repo_chunks: dict[str, int] = defaultdict(int)
    repo_files: dict[str, set] = defaultdict(set)
    spaces: dict[str, int] = defaultdict(int)
    documents: dict[str, int] = defaultdict(int)
    learned = {"active": 0, "superseded": 0, "retired": 0}
    if total:
        for m in col.get(include=["metadatas"])["metadatas"]:
            m = m or {}
            source = m.get("source", "unknown")
            by_source[source] += 1
            if source == "jira":
                key = m.get("jira_key") or m.get("jira_id") or ""
                jira[key.split("-")[0] if "-" in key else (key or "?")] += 1
            elif source == "code":
                repo = m.get("repo_name", "?")
                repo_chunks[repo] += 1
                if m.get("file_path"):
                    repo_files[repo].add(m["file_path"])
            elif source == "confluence":
                spaces[m.get("space_key", "?")] += 1
            elif source in ("document", "sharepoint", "webpage"):
                documents[m.get("file_name") or m.get("title", "?")] += 1
            elif source == "learned":
                state = "retired" if m.get("retired") else "superseded" if m.get("superseded_by") else "active"
                learned[state] += 1
    return {
        "available": True, "total": total, "by_source": dict(by_source),
        "jira_projects": dict(sorted(jira.items())), "confluence_spaces": dict(sorted(spaces.items())),
        "repos": [{"name": r, "files": len(repo_files[r]), "chunks": n} for r, n in sorted(repo_chunks.items())],
        "documents": len(documents), "learned": learned,
    }


async def search(query: str, source: str | None = None, top_k: int = 8) -> list[dict[str, Any]]:
    from oapw.knowledge.rag import get_rag_retriever
    snippets = await get_rag_retriever().retrieve(query, source=source or None, top_k=top_k, min_score=0.0)
    return [{"id": s.id, "title": s.title, "source": s.source, "url": s.url, "score": round(s.score, 3),
             "text": s.text[:1200], "file": s.metadata.get("file_path", "")} for s in snippets]


_SHOWN_META = ("source", "title", "url", "jira_key", "status", "issue_type", "space_key", "repo_name", "file_path",
               "language", "chunk_type", "file_name", "env", "approved_by", "approved_at", "evidence", "superseded_by",
               "supersedes", "retired", "card", "task", "connector", "modified")


def browse(source: str = "", contains: str = "", offset: int = 0, limit: int = 25) -> dict[str, Any]:
    """Page through documents: optional source filter and plain-text 'contains' filter."""
    col = _col()
    kwargs: dict[str, Any] = {"include": ["metadatas", "documents"], "limit": limit, "offset": offset}
    if source:
        kwargs["where"] = {"source": source}
    if contains.strip():
        kwargs["where_document"] = {"$contains": contains.strip()}
    got = col.get(**kwargs)
    docs = [{"id": i, "title": (m or {}).get("title", i), "source": (m or {}).get("source", "?"),
             "meta": {k: v for k, v in (m or {}).items() if k in _SHOWN_META}, "preview": (d or "")[:280]}
            for i, m, d in zip(got["ids"], got["metadatas"], got["documents"], strict=False)]
    return {"docs": docs, "offset": offset, "limit": limit, "more": len(docs) == limit}


def document(doc_id: str) -> dict[str, Any] | None:
    got = _col().get(ids=[doc_id], include=["metadatas", "documents"])
    if not got["ids"]:
        return None
    return {"id": doc_id, "meta": got["metadatas"][0] or {}, "text": got["documents"][0] or ""}


def delete(doc_id: str) -> bool:
    from oapw.team import ledger
    if document(doc_id) is None:
        return False
    _col().delete(ids=[doc_id])
    ledger.log("owner", "kb-delete", doc_id)
    return True


async def sync_connectors(conn_ids: list[str], log: Log, full: bool = False) -> dict[str, Any]:
    """Sync the given connectors of the active project; record when and how each sync went."""
    from oapw import project as projects
    from oapw.knowledge import connectors
    from oapw.knowledge.learned import check_stale
    from oapw.team.store import now

    project = projects.current()
    if project is None:
        raise RuntimeError("No active project.")
    results: dict[str, Any] = {}
    for cid in conn_ids:
        conn = project.connector(cid)
        if conn is None:
            log(f"✗ unknown connector {cid}")
            continue
        log(f"── {conn.name or conn.type} ({connectors.TYPES[conn.type].label})")
        try:
            summary = await connectors.sync(project, conn, lambda m: log(connectors.redact(m)), full=full)
            status = f"ok: {summary['added']} added" + (f", {summary['errors']} errors" if summary["errors"] else "")
        except Exception as exc:
            summary, status = {"error": str(exc)}, f"failed: {connectors.redact(str(exc))[:200]}"
            log(f"✗ {status}")
        results[cid] = summary
        # last_sync is the incremental baseline (the last *complete* sync):
        # advance it only when this run completed without errors. An
        # incomplete run keeps the old baseline, so the next sync re-fetches
        # the same small updated-since window instead of losing its place.
        complete = bool(summary.get("complete", not summary.get("errors"))) and "error" not in summary
        fresh = projects.get(project.slug)              # re-read: the owner may have edited meanwhile
        if not fresh.knowledge.connectors:
            fresh.knowledge.connectors = fresh.connectors_of()
        for c in fresh.knowledge.connectors:
            if c.id == cid:
                if complete:
                    c.last_sync = now()
                else:
                    status = f"incomplete: {status}; baseline kept at {c.last_sync or 'never'}"
                c.last_status = status
        projects.save(fresh)
        if conn.type == "jira":
            stale = check_stale(log)
            if stale:
                log(f"{len(stale)} learned fact(s) may be stale after ticket changes: see Approvals")
    return results


async def upload(name: str, data: bytes) -> int:
    """Store an uploaded document in the project's uploads folder and index it now."""
    import re

    from oapw.knowledge.connectors import uploads_dir
    from oapw.knowledge.documents import extract_text, ingest_document
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")[:120] or "document"
    extract_text(safe, data, rich=False)                  # validate before keeping the file (quick)
    (uploads_dir() / safe).write_bytes(data)
    return await ingest_document("document", safe, data, {"title": safe, "connector": "upload"})


def remove_upload(name: str) -> bool:
    from oapw.knowledge.connectors import uploads_dir
    from oapw.knowledge.documents import doc_key
    path = uploads_dir() / name
    if not path.is_file() or path.parent != uploads_dir():
        return False
    path.unlink()
    col = _col()
    old = col.get(where={"doc_key": doc_key("document", name)})
    if old["ids"]:
        col.delete(ids=old["ids"])
    return True


def uploads() -> list[dict[str, Any]]:
    from oapw.knowledge.connectors import uploads_dir
    return [{"name": p.name, "size": p.stat().st_size} for p in sorted(uploads_dir().iterdir()) if p.is_file()]
