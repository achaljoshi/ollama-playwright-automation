"""Rebuild the knowledge base with Voyage AI embeddings.

1. Jira, Confluence, documents, web pages and learned notes are re-embedded from the text already in
   the knowledge base (voyage-4-large): nothing is fetched again. A rebuild that stops part-way picks
   up where it left off.
2. The knowledge base switches to the Voyage layout (settings "embeddings": "voyage").
3. Code repositories are indexed again (voyage-code-4), parsed by the current parser (syntax trees)
   from the latest code. A repository finished before a stop is not indexed again, and pieces already
   embedded keep their vectors.

Without a payment method on the Voyage account (3 requests and 10K tokens a minute), the rebuild runs
paced to that limit: it takes many hours but finishes, and can be stopped and run again.

The old single collection (nomic-embed-text) is left in place until the owner deletes it on the
Knowledge page; searches no longer use it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

Log = Callable[[str], None]
PAGE = 400


def _set_backend(value: str) -> None:
    from oapw.project import home
    path = home() / "settings.json"
    try:
        current = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        current = {}
    current["embeddings"] = value
    path.write_text(json.dumps(current, indent=1))


def status() -> dict[str, Any]:
    """What the Knowledge page shows: the embedding backend, collection sizes, whether a key is saved."""
    from oapw.knowledge.embeddings import VOYAGE_MODELS, backend, voyage_key
    from oapw.knowledge.vector_store import KnowledgeStore, get_knowledge_store
    out: dict[str, Any] = {"backend": backend(), "voyage_key": bool(voyage_key()), "models": VOYAGE_MODELS,
                           "legacy": 0, "code": 0, "text": 0}
    try:
        store = get_knowledge_store()
        legacy = store.legacy_collection()
        out["legacy"] = legacy.count() if legacy is not None else 0
        split = KnowledgeStore(data_dir=store._data_dir, voyage=object())   # the Voyage layout, read only
        out["code"], out["text"] = split._part("code").count(), split._part("text").count()
    except Exception as exc:
        out["error"] = str(exc)[:200]
    return out


async def rebuild(log: Log, cancelled: Callable[[], bool], code_connectors: list[str] | None = None,
                  sync_code: Callable[[list[str], Log], Any] | None = None) -> dict[str, Any]:
    from oapw.knowledge import embeddings
    from oapw.knowledge.vector_store import (
        KnowledgeStore,
        get_knowledge_store,
        reset_knowledge_store,
    )

    if not embeddings.voyage_key():
        raise RuntimeError("Save the Voyage AI key on the System page first.")
    voyage = embeddings.get_voyage()
    voyage.slow = False                 # find the account's limits again (a payment method may be new)
    voyage.on_notice = log
    base = get_knowledge_store()
    target = KnowledgeStore(data_dir=base._data_dir, voyage=voyage)
    legacy = base.legacy_collection()

    copied = skipped = 0
    start_tokens = voyage.tokens
    if legacy is not None and legacy.count():
        where = {"source": {"$ne": "code"}}
        total = len(legacy.get(where=where, include=[])["ids"])
        log(f"Re-embedding {total} Jira, Confluence, document and learned entries with "
            f"{embeddings.VOYAGE_MODELS['text']}…")
        offset = 0
        text_col = target._part("text")
        while True:
            if cancelled():
                log("Stopped. Run the rebuild again to continue where it stopped.")
                return {"ok": False, "copied": copied, "skipped": skipped, "tokens": voyage.tokens - start_tokens}
            got = legacy.get(where=where, include=["documents", "metadatas"], limit=PAGE, offset=offset)
            ids = got.get("ids") or []
            if not ids:
                break
            offset += len(ids)
            have = set(text_col.get(ids=ids, include=[])["ids"])
            docs = [{"id": i, "text": d or "", "metadata": m or {}}
                    for i, d, m in zip(ids, got["documents"], got["metadatas"], strict=False) if i not in have]
            skipped += len(ids) - len(docs)
            if docs:
                await target.add_batch(docs)
                copied += len(docs)
            log(f"  {offset}/{total} done ({voyage.tokens - start_tokens:,} tokens so far)")
    else:
        log("No earlier knowledge base to copy from: Jira, Confluence and documents fill in on their next sync.")

    _set_backend("voyage")
    reset_knowledge_store()
    log(f"✓ The knowledge base now uses Voyage AI ({embeddings.VOYAGE_MODELS['code']} for code, "
        f"{embeddings.VOYAGE_MODELS['text']} for text).")

    result: dict[str, Any] = {"ok": True, "copied": copied, "skipped": skipped}
    if code_connectors and sync_code is not None:
        log(f"Indexing code again in full ({len(code_connectors)} connector(s)): parsed by syntax tree, "
            f"embedded with {embeddings.VOYAGE_MODELS['code']}…")
        result["code"] = await sync_code(code_connectors, log)
    result["tokens"] = voyage.tokens - start_tokens
    log(f"✓ Rebuild finished: {copied} entries re-embedded, {result['tokens']:,} Voyage tokens.")
    return result


def drop_legacy() -> bool:
    """Delete the old nomic-embed-text collection (only after the rebuild; the owner asks for it)."""
    from oapw.knowledge.embeddings import backend
    from oapw.knowledge.vector_store import _COLLECTION, get_knowledge_store
    if backend() != "voyage":
        raise RuntimeError("Rebuild the knowledge base with Voyage AI first.")
    try:
        get_knowledge_store()._get_client().delete_collection(_COLLECTION)
        return True
    except Exception:
        return False
