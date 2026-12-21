"""ChromaDB vector store — the knowledge base behind RAG retrieval.

Two layouts, chosen by the embedding backend (oapw.knowledge.embeddings.backend()):
  * Voyage: two collections, because code and prose are embedded by different models and their vectors
    are never compared with each other:
        kb_code_voyage   source == "code"            (voyage-code-4)
        kb_text_voyage   everything else             (voyage-4-large)
    A search limited to code (or to non-code sources) asks one collection; an open search asks both and
    merges the two rankings by reciprocal-rank fusion.
  * Ollama (local, the layout before the rebuild): one collection, oapw_knowledge (nomic-embed-text).

Callers that need raw collection access (counts, metadata gets, deletes) use ``_get_collection()``,
which returns one object with the same get / delete / update / count / upsert calls over both layouts.
ChromaDB is optional; a helpful error is raised if it is not installed.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_COLLECTION = "oapw_knowledge"                       # Ollama layout (and the knowledge base before rebuild)
VOYAGE_COLLECTIONS = {"code": "kb_code_voyage", "text": "kb_text_voyage"}
# Search index settings. Chroma's defaults (search_ef 10) are fast but approximate: on 36,000 entries
# a quarter of a query's true top 30 was missing, the true first result among them. A wider search
# costs a few milliseconds and finds what an exact search finds.
HNSW = {"hnsw:space": "cosine", "hnsw:construction_ef": 200, "hnsw:search_ef": 200}
_RRF_K = 60


class KnowledgeStoreUnavailable(RuntimeError):
    """chromadb (the optional `knowledge` extra) is not installed."""


@dataclass
class SearchResult:
    id: str
    text: str
    metadata: dict[str, Any]
    distance: float
    score: float = field(init=False)
    # Fusion/rank score (issue #21): comparable across rankings, unlike raw
    # per-model distances. Set by fuse(); retrieval orders by it whenever
    # the reranker did not run.
    rank_score: float = 0.0

    def __post_init__(self) -> None:
        self.score = max(0.0, min(1.0, 1.0 - self.distance))


def sources_in(where: dict | None) -> set[str] | None:
    """The sources a Chroma filter is limited to (None = any source)."""
    if not where:
        return None
    if "source" in where:
        v = where["source"]
        if isinstance(v, str):
            return {v}
        if isinstance(v, dict):
            if "$eq" in v:
                return {v["$eq"]}
            if "$in" in v:
                return set(v["$in"])
        return None
    if "$and" in where:
        found = None
        for part in where["$and"]:
            s = sources_in(part)
            if s is not None:
                found = s if found is None else found & s
        return found
    if "$or" in where:
        out: set[str] = set()
        for part in where["$or"]:
            s = sources_in(part)
            if s is None:
                return None
            out |= s
        return out
    return None


def spaces_for(where: dict | None) -> list[str]:
    s = sources_in(where)
    if s is None:
        return ["code", "text"]
    spaces = []
    if "code" in s:
        spaces.append("code")
    if s - {"code"}:
        spaces.append("text")
    return spaces or ["text"]


class SplitCollection:
    """Two Chroma collections that behave as one for gets, deletes, updates, counts and upserts."""

    def __init__(self, code: Any, text: Any) -> None:
        self.parts = {"code": code, "text": text}

    def _targets(self, where: dict | None) -> list[Any]:
        return [self.parts[s] for s in spaces_for(where)]

    def count(self) -> int:
        return sum(c.count() for c in self.parts.values())

    def get(self, ids: list[str] | None = None, where: dict | None = None, limit: int | None = None,
            offset: int | None = None, include: list[str] | None = None, **kw: Any) -> dict[str, Any]:
        include = include or ["documents", "metadatas"]
        out: dict[str, Any] = {"ids": [], **{k: [] for k in include}}
        skip, room = offset or 0, limit
        for col in (self.parts.values() if ids else self._targets(where)):
            if room is not None and room <= 0:
                break
            args: dict[str, Any] = {"include": include}
            if ids:
                args["ids"] = ids
            if where:
                args["where"] = where
            if skip:
                n = col.count() if not where and not ids else len(col.get(where=where, ids=ids, include=[])["ids"])
                if skip >= n:
                    skip -= n
                    continue
                args["offset"] = skip
                skip = 0
            if room is not None:
                args["limit"] = room
            got = col.get(**args)
            out["ids"] += got.get("ids") or []
            for k in include:
                vals = got.get(k)
                out[k] += list(vals) if vals is not None else []
            if room is not None:
                room -= len(got.get("ids") or [])
        return out

    def delete(self, ids: list[str] | None = None, where: dict | None = None) -> None:
        for col in (self.parts.values() if ids else self._targets(where)):
            if ids:
                have = col.get(ids=ids, include=[])["ids"]     # only what this part holds (no warnings)
                if have:
                    col.delete(ids=have)
            else:
                col.delete(where=where)

    def update(self, ids: list[str], metadatas: list[dict] | None = None, **kw: Any) -> None:
        for col in self.parts.values():
            have = set(col.get(ids=ids, include=[])["ids"])
            pick = [i for i, x in enumerate(ids) if x in have]
            if pick:
                args: dict[str, Any] = {"ids": [ids[i] for i in pick]}
                if metadatas is not None:
                    args["metadatas"] = [metadatas[i] for i in pick]
                for k, v in kw.items():
                    args[k] = [v[i] for i in pick]
                col.update(**args)

    def upsert(self, ids: list[str], embeddings: list, documents: list[str], metadatas: list[dict]) -> None:
        raise RuntimeError("add documents through KnowledgeStore.add/add_batch (they pick the right model)")


class KnowledgeStore:
    """ChromaDB-backed vector store for the knowledge base."""

    def __init__(
        self,
        data_dir: str | None = None,
        embedding_service=None,
        voyage=None,
    ) -> None:
        self._data_dir = data_dir
        self._embedding_service = embedding_service
        self._voyage = voyage
        self._client = None
        self._collection: Any = None
        self._parts: dict[str, Any] = {}

    # ── Layout ────────────────────────────────────────────────────────────────

    @property
    def split(self) -> bool:
        """Voyage layout (two collections). An explicit embedding service (tests) keeps one collection."""
        if self._voyage is not None:
            return True
        if self._embedding_service is not None:
            return False
        from oapw.knowledge.embeddings import backend
        return backend() == "voyage"

    def _get_embedding_service(self):
        if self._embedding_service is None:
            from oapw.knowledge.embeddings import get_embedding_service
            self._embedding_service = get_embedding_service()
        return self._embedding_service

    def _get_voyage(self):
        if self._voyage is None:
            from oapw.knowledge.embeddings import get_voyage
            self._voyage = get_voyage()
        return self._voyage

    def _get_client(self):
        if self._client is None:
            try:
                import chromadb
            except ImportError as exc:
                raise KnowledgeStoreUnavailable(
                    "chromadb is not installed. Run: poetry install"
                ) from exc
            if self._data_dir:
                self._client = chromadb.PersistentClient(
                    path=str(self._data_dir),
                    settings=chromadb.Settings(anonymized_telemetry=False),
                )
            else:
                self._client = chromadb.EphemeralClient()
        return self._client

    def _part(self, space: str):
        if space not in self._parts:
            self._parts[space] = self._get_client().get_or_create_collection(
                name=collection_name(space), metadata=dict(HNSW))
            self._guard_embedding_space(self._parts[space])
        return self._parts[space]

    def _get_collection(self):
        """The whole knowledge base as one collection-like object."""
        if self.split:
            return SplitCollection(self._part("code"), self._part("text"))
        if self._collection is None:
            self._collection = self._get_client().get_or_create_collection(
                name=_COLLECTION,
                metadata=dict(HNSW),
            )
            self._guard_embedding_space(self._collection)
        return self._collection

    def _embedding_identity(self) -> str:
        """Current embedding model identity, when it can be known cheaply."""
        svc = self._embedding_service
        if svc is not None:
            return str(getattr(svc, "model", "") or getattr(svc, "model_name", "") or "")
        if self._voyage is not None:
            return str(getattr(self._voyage, "model", "") or "")
        return ""

    def _guard_embedding_space(self, collection: Any) -> None:
        """Issue #21: a collection records the embedding model that built
        it; opening it with a different model configured is an error naming
        both, never a silent mix of two vector spaces."""
        identity = self._embedding_identity()
        if not identity:
            return
        stored = (getattr(collection, "metadata", None) or {}).get("embedding_model", "")
        if stored and stored != identity:
            raise KnowledgeStoreUnavailable(
                f"collection '{collection.name}' was embedded with '{stored}' but the "
                f"configured embedding model is '{identity}': rebuild the knowledge "
                "base (kb sync / refresh-index) before searching it")
        if not stored:
            with contextlib.suppress(Exception):
                collection.modify(metadata={**(collection.metadata or {}),
                                            "embedding_model": identity})

    def legacy_collection(self):
        """The single nomic-embed-text collection (read by the rebuild), or None when there is none."""
        try:
            return self._get_client().get_collection(_COLLECTION)
        except Exception:
            return None

    # ── Writes ────────────────────────────────────────────────────────────────

    async def add(
        self,
        doc_id: str,
        text: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Add or update a single document."""
        await self.add_batch([{"id": doc_id, "text": text, "metadata": metadata or {}}])

    async def add_batch(self, docs: list[dict[str, Any]]) -> None:
        """Add multiple documents in one batch.

        This is the choke point every ingestion path passes through (tickets,
        pages, code, documents, webpages, learned notes), so secret redaction
        happens here — before embedding (nothing unredacted reaches Voyage),
        before storage, and over string metadata too (a secret pasted into a
        ticket title lives in metadata, not just in the body).
        """
        if not docs:
            return
        from oapw.knowledge import rag_config
        if rag_config.get().redact_secrets:
            from oapw.knowledge.text_prep import redact_secrets
            docs = [{**d, "text": redact_secrets(d["text"]),
                     "metadata": {k: (redact_secrets(v) if isinstance(v, str) else v)
                                  for k, v in (d.get("metadata") or {}).items()}}
                    for d in docs]
        if not self.split:
            embeddings = await self._get_embedding_service().embed_batch([d["text"] for d in docs])
            self._get_collection().upsert(
                ids=[d["id"] for d in docs],
                embeddings=embeddings,
                documents=[d["text"][:8000] for d in docs],
                metadatas=[d.get("metadata", {}) for d in docs],
            )
            return
        from oapw.knowledge.embeddings import space_for
        voyage = self._get_voyage()
        for space in ("code", "text"):
            group = [d for d in docs if space_for((d.get("metadata") or {}).get("source")) == space]
            if not group:
                continue
            # A piece already embedded with the same text keeps its vector: only its metadata is updated.
            # (A re-sync of unchanged code, or a rebuild that stopped part-way, costs no tokens again.)
            part = self._part(space)
            have = part.get(ids=[d["id"] for d in group], include=["documents"])
            texts = {d["id"]: d["text"][:8000] for d in group}
            same = {i for i, t in zip(have.get("ids") or [], have.get("documents") or [], strict=False)
                    if t is not None and t == texts.get(i)}
            if same:
                kept = [d for d in group if d["id"] in same]
                part.update(ids=[d["id"] for d in kept], metadatas=[d.get("metadata", {}) for d in kept])
                group = [d for d in group if d["id"] not in same]
                if not group:
                    continue
            def store_group(docs_group: list[dict[str, Any]], vectors: list[list[float]],
                            space: str = space) -> None:
                # The other collection must not keep an older copy (a document whose source changed).
                other = self._part("text" if space == "code" else "code")
                stale = other.get(ids=[d["id"] for d in docs_group], include=[])["ids"]
                if stale:
                    other.delete(ids=stale)
                self._part(space).upsert(
                    ids=[d["id"] for d in docs_group], embeddings=vectors,
                    documents=[d["text"][:8000] for d in docs_group],
                    metadatas=[d.get("metadata", {}) for d in docs_group],
                )
                self._keyword_upsert(space, [d["id"] for d in docs_group],
                                     [d["text"][:8000] for d in docs_group])

            from oapw.knowledge.embeddings import EmbeddingError
            try:
                vectors = await voyage.embed_documents([d["text"] for d in group], space)
                store_group(group, vectors)
            except EmbeddingError:
                # One record's embedding failure must not sink the whole batch:
                # store every document that embeds on its own, then re-raise so
                # the caller still counts the failure (and keeps its sync
                # baseline). Stored documents are skipped cheaply on the retry
                # by the same-text check above.
                first_error: EmbeddingError | None = None
                for d in group:
                    try:
                        store_group([d], await voyage.embed_documents([d["text"]], space))
                    except EmbeddingError as exc:
                        first_error = first_error or exc
                if first_error is not None:
                    raise first_error from None

    def _keyword_upsert(self, space: str, ids: list[str], texts: list[str]) -> None:
        """Keep the keyword index in step (only once it exists: the first search builds it in full)."""
        try:
            from oapw.knowledge.keyword import get_index
            index = get_index()
            name = collection_name(space)
            if index.size(name):
                index.upsert(name, ids, texts)
        except Exception:
            pass

    # ── Reads ─────────────────────────────────────────────────────────────────

    async def search(
        self,
        query: str,
        top_k: int = 5,
        where: dict | None = None,
    ) -> list[SearchResult]:
        """Semantic search — returns top_k most similar documents."""
        if not self.split:
            emb = await self._get_embedding_service().embed(query)
            return self._query(self._get_collection(), emb, top_k, where)
        from oapw.knowledge import rag_config
        cfg = rag_config.get()
        voyage = self._get_voyage()
        ranked: list[list[SearchResult]] = []
        for space in spaces_for(where):
            emb = await voyage.embed_query(query, space)
            hits = self._query(self._part(space), emb, top_k, where)
            for h in hits:
                h.score = min(1.0, h.score * score_scale(space))
            if cfg.hybrid:
                hits = self._with_keywords(space, query, hits, top_k, where, cfg)
            ranked.append(hits)
        if len(ranked) == 1:
            return ranked[0]
        return fuse(ranked, top_k)

    def _with_keywords(self, space: str, query: str, dense: list[SearchResult], top_k: int,
                       where: dict | None, cfg: Any) -> list[SearchResult]:
        """Dense hits plus keyword hits; each entry keeps the higher of its two scores."""
        from oapw.knowledge import keyword
        try:
            index = keyword.get_index()
            name = collection_name(space)
            part = self._part(space)
            if not index.size(name) and part.count():
                index.build(name, part)
            found = index.search(name, query, limit=cfg.keyword_candidates * (5 if where else 1))
        except Exception:
            return dense
        if not found:
            return dense
        terms = keyword.words(query)
        idf = keyword.get_index().idf(name, terms)
        got = part.get(ids=[i for i, _ in found], include=["documents", "metadatas"])
        docs = {i: (d or "", m or {}) for i, d, m in zip(got["ids"], got["documents"], got["metadatas"], strict=False)}
        best = {h.id: h for h in dense}
        added = 0
        for doc_id, _ in found:
            if doc_id not in docs:
                continue                                  # deleted since it was indexed
            text, meta = docs[doc_id]
            if not keyword.matches_where(meta, where):
                continue
            score = cfg.keyword_score * keyword.coverage(text, terms, idf)
            if doc_id in best:
                best[doc_id].score = max(best[doc_id].score, score)
            elif added < cfg.keyword_candidates:
                best[doc_id] = SearchResult(id=doc_id, text=text, metadata=meta, distance=1.0 - score)
                added += 1
        return sorted(best.values(), key=lambda h: -h.score)[:max(top_k, len(dense))]

    @staticmethod
    def _query(col, emb: list[float], top_k: int, where: dict | None) -> list[SearchResult]:
        count = col.count()
        if count == 0:
            return []
        kwargs: dict[str, Any] = {"query_embeddings": [emb], "n_results": min(top_k, max(1, count))}
        if where:
            kwargs["where"] = where
        results = col.query(**kwargs)
        return [
            SearchResult(
                id=results["ids"][0][i],
                text=results["documents"][0][i],
                metadata=results["metadatas"][0][i],
                distance=results["distances"][0][i],
            )
            for i in range(len(results["ids"][0]))
        ]

    def fetch(self, where: dict, limit: int = 20) -> list[SearchResult]:
        """Documents matching metadata exactly (no embedding), e.g. one file of a repo or one Jira ticket."""
        try:
            got = self._get_collection().get(where=where, limit=limit, include=["documents", "metadatas"])
        except Exception:
            return []
        return [SearchResult(id=i, text=d or "", metadata=m or {}, distance=0.0)
                for i, d, m in zip(got["ids"], got["documents"], got["metadatas"], strict=False)]

    def exists(self, doc_id: str) -> bool:
        try:
            return len(self._get_collection().get(ids=[doc_id])["ids"]) > 0
        except Exception:
            return False

    def delete(self, doc_id: str) -> None:
        self.delete_ids([doc_id])

    def delete_ids(self, ids: list[str]) -> int:
        """Remove documents everywhere they live: the vector collection(s) and the keyword index.

        Deleting only from Chroma leaves the FTS rows behind, so removed content
        would keep matching keyword search (and its text would stay on disk).
        Returns how many ids were handed to the collection delete.
        """
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return 0
        try:
            self._get_collection().delete(ids=ids)
        except Exception as exc:
            # Issue #25: a failed delete must be visible — silent swallowing
            # makes a corrupt collection look like an empty one.
            logger.warning("vector delete of %d ids failed: %s", len(ids), exc)
        try:
            from oapw.knowledge import keyword
            index = keyword.get_index()
            names = [collection_name(s) for s in VOYAGE_COLLECTIONS] if self.split else [_COLLECTION]
            for name in names:
                index.delete(name, ids)
        except Exception as exc:
            logger.warning("keyword-index delete of %d ids failed: %s", len(ids), exc)
        return len(ids)

    def count(self) -> int:
        try:
            return self._get_collection().count()
        except Exception:
            return 0

    def clear(self) -> None:
        try:
            if self.split:
                for name in VOYAGE_COLLECTIONS.values():
                    try:
                        self._get_client().delete_collection(name)
                    except Exception:
                        pass
                self._parts.clear()
            else:
                self._get_client().delete_collection(_COLLECTION)
                self._collection = None
        except Exception:
            pass


# Cosine similarity runs lower for voyage-code-4 (question vs code) than for voyage-4-large (question vs
# prose). Measured on a real knowledge base: code answers to relevant questions 0.15-0.33, to unrelated
# ones ~0.01; Jira and wiki answers 0.37-0.66 relevant, 0.14-0.26 unrelated. Code scores are scaled so
# both spaces share one range (rag.code_scale): the retriever's cut-off (0.3) and its trust weights then mean the same
# for code as for text, and an open search does not rank every ticket above every piece of code.
def score_scale(space: str) -> float:
    from oapw.knowledge import rag_config
    return rag_config.get().code_scale if space == "code" else 1.0


def collection_name(space: str) -> str:
    """The collection of a space (``rag.text_collection`` points text at an experiment's collection)."""
    if space == "text":
        from oapw.knowledge import rag_config
        return rag_config.get().text_collection or VOYAGE_COLLECTIONS["text"]
    return VOYAGE_COLLECTIONS[space]


def fuse(rankings: list[list[SearchResult]], top_k: int) -> list[SearchResult]:
    """Reciprocal-rank fusion of rankings whose distances are not comparable (different models)."""
    score: dict[str, float] = {}
    best: dict[str, SearchResult] = {}
    for ranking in rankings:
        for rank, r in enumerate(ranking):
            score[r.id] = score.get(r.id, 0.0) + 1.0 / (_RRF_K + rank + 1)
            if r.id not in best or r.distance < best[r.id].distance:
                best[r.id] = r
    order = sorted(score, key=lambda i: -score[i])
    out = []
    for i in order[:top_k]:
        best[i].rank_score = score[i]   # keep the RRF order machine-readable (issue #21)
        out.append(best[i])
    return out


_store: KnowledgeStore | None = None


def get_knowledge_store() -> KnowledgeStore:
    global _store
    if _store is None:
        from oapw.core.config import get_config
        _store = KnowledgeStore(data_dir=str(get_config().data_dir / "chroma"))
    return _store


def reset_knowledge_store() -> None:
    global _store
    _store = None


def refresh_collection(client: Any, name: str, log: Any = None, page: int = 1000) -> int:
    """Rebuild a collection's search index from its stored vectors (no re-embedding).

    For an index built with older settings, or one that many deletes and re-adds of the same IDs have
    left unable to return some entries. Copies everything into a new collection with ``HNSW``
    settings, checks the count, then swaps it in under the same name.
    """
    old = client.get_collection(name)
    tmp_name = f"{name}__refresh"
    try:
        client.delete_collection(tmp_name)
    except Exception:
        pass
    new = client.create_collection(tmp_name, metadata=dict(HNSW))
    offset = 0
    while True:
        got = old.get(include=["embeddings", "documents", "metadatas"], limit=page, offset=offset)
        if not got["ids"]:
            break
        new.upsert(ids=got["ids"], embeddings=got["embeddings"], documents=got["documents"],
                   metadatas=got["metadatas"])
        offset += len(got["ids"])
        if log:
            log(f"  {name}: {offset}")
    if new.count() != old.count():
        client.delete_collection(tmp_name)
        raise RuntimeError(f"{name}: copied {new.count()} of {old.count()}; the collection was left as it was")
    client.delete_collection(name)
    new.modify(name=name)
    return offset
