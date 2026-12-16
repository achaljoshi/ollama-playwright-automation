"""RAG retriever — semantic search over the knowledge base with provenance."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

LEARNED_WEIGHT = 1.1          # owner-approved, observed on the real application
STALE_AFTER_DAYS = (365, 730)  # wiki pages not edited for 1 / 2 years are trusted a little less each step


def source_weights() -> dict[str, float]:
    """The active project's trust per source (defaults: Jira and code above wiki pages and documents)."""
    from oapw.project.profile import DEFAULT_SOURCE_WEIGHTS
    try:
        from oapw.project import current
        p = current()
        return {**DEFAULT_SOURCE_WEIGHTS, **(p.source_weights if p else {})}
    except Exception:
        return dict(DEFAULT_SOURCE_WEIGHTS)


def staleness(metadata: dict[str, Any], today: dt.date | None = None) -> float:
    """1.0 for documents edited recently; 0.9 after a year, 0.8 after two (only for dated documents)."""
    when = str(metadata.get("last_modified") or metadata.get("modified") or "")[:10]
    try:
        age = ((today or dt.date.today()) - dt.date.fromisoformat(when)).days
    except ValueError:
        return 1.0
    return 0.8 if age > STALE_AFTER_DAYS[1] else 0.9 if age > STALE_AFTER_DAYS[0] else 1.0


def trust_order(weights: dict[str, float]) -> str:
    """'JIRA, CODE > DOCUMENT > CONFLUENCE, …' — highest trust first, equal ones together."""
    groups: dict[float, list[str]] = {}
    for src, w in weights.items():
        groups.setdefault(round(w, 2), []).append(src.upper())
    return " > ".join(", ".join(sorted(groups[w])) for w in sorted(groups, reverse=True))


@dataclass
class KnowledgeSnippet:
    id: str
    text: str
    source: str        # "jira" | "confluence"
    title: str
    url: str
    score: float
    metadata: dict[str, Any]


class RAGRetriever:
    """Retrieves relevant knowledge snippets for LLM context injection."""

    def __init__(self, store=None) -> None:
        self._store = store

    def _get_store(self):
        if self._store is None:
            from oapw.knowledge.vector_store import get_knowledge_store
            self._store = get_knowledge_store()
        return self._store

    async def retrieve(
        self,
        query: str,
        source: str | None = None,
        linked_jira: list[str] | None = None,
        top_k: int = 3,
        min_score: float = 0.3,
        where: dict | None = None,
    ) -> list[KnowledgeSnippet]:
        """Find the top_k most relevant knowledge snippets for a query (``where``: extra metadata filters)."""
        clauses = ([{"source": source}] if source else []) + [{k: v} for k, v in (where or {}).items()]
        where = clauses[0] if len(clauses) == 1 else {"$and": clauses} if clauses else None
        results = await self._get_store().search(query, top_k=top_k * 3, where=where)
        weights = source_weights()

        snippets: list[KnowledgeSnippet] = []
        for r in results:
            if r.score < min_score:
                continue
            # Replaced or retired knowledge stays in the store as history but is never retrieved.
            if r.metadata.get("superseded_by") or r.metadata.get("retired"):
                continue
            score = r.score
            src = r.metadata.get("source", "")
            if linked_jira and r.metadata.get("jira_id") in linked_jira:
                score = min(1.0, score * 1.2)
            if src == "learned":
                score = min(1.0, score * LEARNED_WEIGHT)
            else:
                score = min(1.0, score * weights.get(src, 1.0) * staleness(r.metadata))
            snippets.append(KnowledgeSnippet(
                id=r.id,
                text=r.text,
                source=r.metadata.get("source", "unknown"),
                title=r.metadata.get("title", r.id),
                url=r.metadata.get("url", ""),
                score=score,
                metadata=r.metadata,
            ))

        snippets.sort(key=lambda s: s.score, reverse=True)
        return snippets[:top_k]

    def format_context(
        self,
        snippets: list[KnowledgeSnippet],
        max_chars: int = 3000,
    ) -> str:
        """Format snippets as a markdown block for LLM context injection."""
        if not snippets:
            return ""
        lines = ["## Relevant context from knowledge base\n"]
        if len({s.source for s in snippets}) > 1:
            lines.append("When these sources disagree, trust them in this order: LEARNED (approved by the owner) > "
                         + trust_order(source_weights())
                         + ". Wiki pages and documents may be out of date; tickets and code show what is built.\n")
        total = 0
        for s in snippets:
            header = f"### {s.title} [{s.source.upper()}] (relevance: {s.score:.2f})"
            edited = str(s.metadata.get("last_modified") or s.metadata.get("modified") or "")[:10]
            if edited:
                header += f" (last edited {edited})"
            if s.url:
                header += f"\nURL: {s.url}"
            body = s.text[:500]
            entry = f"{header}\n{body}\n\n"
            if total + len(entry) > max_chars:
                break
            lines.append(entry)
            total += len(entry)
        return "\n".join(lines)


_retriever: RAGRetriever | None = None


def get_rag_retriever() -> RAGRetriever:
    global _retriever
    if _retriever is None:
        _retriever = RAGRetriever()
    return _retriever


def reset_rag_retriever() -> None:
    global _retriever
    _retriever = None
