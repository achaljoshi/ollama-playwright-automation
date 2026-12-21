"""RAG retriever — semantic search over the knowledge base with provenance."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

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
    if not when:
        return 0.95   # undated is not fully trusted (issue #22)
    try:
        age = ((today or dt.date.today()) - dt.date.fromisoformat(when)).days
    except ValueError:
        return 1.0
    return 0.8 if age > STALE_AFTER_DAYS[1] else 0.9 if age > STALE_AFTER_DAYS[0] else 1.0


def weighted_score(result: Any, weights: dict[str, float], linked_jira: list[str] | None = None) -> float:
    """A search result's final score: raw relevance with trust, staleness and boosts applied.

    This is the score refusal thresholds judge and snippets carry, so a stale or
    low-trust hit cannot pass on its raw score and then be answered from below the
    stated threshold, and a boosted hit is not dropped before its boost counts.
    """
    score = float(result.score)
    src = result.metadata.get("source", "")
    if linked_jira and result.metadata.get("jira_id") in linked_jira:
        score = min(1.0, score * 1.2)
    if src == "learned":
        return min(1.0, score * LEARNED_WEIGHT)
    return min(1.0, score * weights.get(src, 1.0) * staleness(result.metadata))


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
        min_score: float | None = None,
        where: dict | None = None,
        answer: bool = False,
    ) -> list[KnowledgeSnippet]:
        """Find the top_k most relevant knowledge snippets for a query (``where``: extra metadata filters).

        Steps (each switchable in ``rag_config``): similarity search, plus keyword search when
        ``hybrid``; optional rewrites of the question (``multi_query``); retired and replaced entries
        dropped; Voyage reranking of the candidates (``rerank``); trust weights and age; the best chunk
        of each ticket or page (``one_per_parent``); threshold; top_k; neighbouring chunks added to the
        text (``expand_parent``). ``answer`` is for Ask the KB: a stricter threshold, so a question the
        knowledge base cannot answer gets no sources rather than weak ones.
        """
        from oapw.knowledge import rag_config
        cfg = rag_config.get()
        explicit_min_score = min_score is not None
        if min_score is None:
            min_score = cfg.ask_min_score if answer else cfg.min_score
        clauses = ([{"source": source}] if source else []) + [{k: v} for k, v in (where or {}).items()]
        where = clauses[0] if len(clauses) == 1 else {"$and": clauses} if clauses else None
        wide = top_k * max(1, cfg.candidates)
        if cfg.rerank:
            wide = max(wide, cfg.rerank_candidates)
        queries = [query] + (await rewrite_query(query) if cfg.multi_query else [])
        results: dict[str, Any] = {}
        for q in queries:
            for r in await self._get_store().search(q, top_k=wide, where=where):
                if r.id not in results or r.score > results[r.id].score:
                    results[r.id] = r
        found = [r for r in results.values() if not (r.metadata.get("superseded_by") or r.metadata.get("retired"))]
        reranked = False
        if cfg.rerank and found:
            found, reranked = await rerank(query, found, cfg)
            if reranked and not explicit_min_score:
                # Reranker relevance and dense similarity live on different scales: only a
                # rerank that actually ran may swap in the reranker thresholds. On any
                # fallback the dense thresholds above stay in force.
                min_score = cfg.rerank_answer_min_score if answer else cfg.rerank_min_score
        weights = source_weights()

        snippets: list[KnowledgeSnippet] = []
        for r in found:
            # The refusal threshold judges the final weighted score — the score the
            # snippet is returned and cited with — never the raw score. Trust,
            # staleness and boosts may therefore move an item across the line in
            # either direction, and no returned snippet sits below min_score.
            score = weighted_score(r, weights, linked_jira)
            if score < min_score:
                continue
            snippets.append(KnowledgeSnippet(
                id=r.id,
                text=r.text,
                source=r.metadata.get("source", "unknown"),
                title=r.metadata.get("title", r.id),
                url=r.metadata.get("url", ""),
                score=score,
                metadata=r.metadata,
            ))

        # Snippet scores here are the *weighted* scores (source weights,
        # staleness, boosts applied in weighted_score) — the calibrated,
        # comparable scale — so ordering by them is correct at this level.
        # The incomparable-raw-score problem lives one level down, in the
        # store's fusion, which now carries rank_score (issue #21).
        snippets.sort(key=lambda s: s.score, reverse=True)
        if cfg.one_per_parent:
            seen: set[str] = set()
            kept = []
            for s in snippets:
                parent = str(s.metadata.get("parent") or s.id)
                if parent not in seen:
                    seen.add(parent)
                    kept.append(s)
            snippets = kept
        snippets = snippets[:top_k]
        if cfg.expand_parent:
            self._expand(snippets)
        return snippets

    def _expand(self, snippets: list[KnowledgeSnippet]) -> None:
        """Give each matched chunk of a ticket or page its neighbours (small to big)."""
        want: dict[str, list[str]] = {}
        for s in snippets:
            parent, n, total = s.metadata.get("parent"), int(s.metadata.get("chunk") or 0), int(s.metadata.get("chunks") or 0)
            if not parent or total < 2 or not n:
                continue
            want[s.id] = [parent if k == 1 else f"{parent}#{k}" for k in (n - 1, n + 1) if 1 <= k <= total]
        ids = sorted({i for v in want.values() for i in v})
        if not ids:
            return
        try:
            got = self._get_store()._get_collection().get(ids=ids, include=["documents"])
        except Exception:
            return
        texts = dict(zip(got.get("ids") or [], got.get("documents") or [], strict=False))
        for s in snippets:
            if s.id not in want:
                continue
            header = s.text.split("\n\n", 1)[0]
            def body(t: str, header: str = header) -> str:
                return t[len(header):].lstrip() if t.startswith(header) else t
            n = int(s.metadata.get("chunk") or 0)
            before = [texts[i] for i in want[s.id] if i in texts and _chunk_no(i) < n]
            after = [texts[i] for i in want[s.id] if i in texts and _chunk_no(i) > n]
            s.text = "\n\n…\n\n".join([header] + [body(t) for t in before] + [body(s.text)] + [body(t) for t in after])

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
        picked: list[tuple[KnowledgeSnippet, str]] = []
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
            picked.append((s, entry))
            total += len(entry)
        from oapw.knowledge import rag_config
        if rag_config.get().edge_order:                 # what fits the budget, strongest at both ends
            order = order_edges([s for s, _ in picked])
            picked = sorted(picked, key=lambda p: order.index(p[0]))
        lines += [entry for _, entry in picked]
        return "\n".join(lines)


def _chunk_no(entry_id: str) -> int:
    tail = entry_id.rsplit("#", 1)
    return int(tail[1]) if len(tail) == 2 and tail[1].isdigit() else 1


async def rerank(query: str, results: list[Any], cfg: Any) -> tuple[list[Any], bool]:
    """Reorder candidates with Voyage's reranker; its relevance (0-1) becomes the score.

    The reranker reads the question and each candidate together, so its scores are comparable across
    code and prose. Returns ``(results, True)`` only when the reranker actually ran; on any
    failure (including no Voyage key, i.e. every pure-Ollama install) it returns
    ``(results, False)`` with the search scores untouched, so callers keep the dense
    thresholds instead of judging dense scores against reranker ones. The fallback is
    logged, never silent.
    """
    try:
        from oapw.knowledge.embeddings import get_voyage, voyage_key
        if not voyage_key():
            logger.warning("rerank skipped: no Voyage key configured; dense scores and thresholds apply")
            return results, False
        sdk = get_voyage()._sdk()
        got = await sdk.rerank(query, [r.text[:4000] or " " for r in results], model=cfg.rerank_model,
                               truncation=True)
        get_voyage().tokens += int(getattr(got, "total_tokens", 0) or 0)
    except Exception as exc:
        logger.warning("rerank failed (%s: %s); dense scores and thresholds apply", type(exc).__name__, exc)
        return results, False
    for item in got.results:
        results[item.index].score = float(item.relevance_score)
    return sorted(results, key=lambda r: -r.score), True


async def rewrite_query(query: str) -> list[str]:
    """Three rewordings of the question by the fast model (``multi_query``); none if it fails."""
    try:
        from oapw.team.llm import TeamLLM
        text = await TeamLLM("ask").text(
            "Rewrite this search question three different ways a QA engineer might phrase it, using the "
            "words a ticket, a wiki page or source code would use. One per line, no numbering, nothing "
            f"else.\n\nQuestion: {query}", intent="draft", temperature=0.3)
    except Exception:
        return []
    lines = [line.strip(" -*0123456789.\t") for line in text.splitlines()]
    return [line for line in lines if len(line) > 8][:3]


def order_edges(snippets: list[Any]) -> list[Any]:
    """Strongest first and last, weaker ones in the middle (models read the ends of a prompt best)."""
    ranked = sorted(snippets, key=lambda s: -s.score)
    front, back = ranked[0::2], ranked[1::2]
    return front + back[::-1]


_retriever: RAGRetriever | None = None


def get_rag_retriever() -> RAGRetriever:
    global _retriever
    if _retriever is None:
        _retriever = RAGRetriever()
    return _retriever


def reset_rag_retriever() -> None:
    global _retriever
    _retriever = None
