"""Ask the knowledge base — a question answered only from the project's KB, with numbered citations.

Useful for QA every day: "what should happen when a worker's licence expires?", "which roles can
delete a job?", "what does the API return for a duplicate email?".
"""

from __future__ import annotations

from typing import Any

from oapw.team.llm import as_data

_PROMPT = """Answer the question using ONLY the numbered sources. Cite sources like [1] or [2][3] after each claim.
If the sources do not answer it, say so and say what is missing. Be concise; use bullet points for lists.

Question: {question}

Sources:
{sources}
"""


_STRICT = """Answer the question using ONLY the numbered sources below.
- After every sentence, cite the sources it rests on, like [1] or [2][3].
- Do not add anything the sources do not say. If they disagree, say so and cite both.
- If the sources do not answer the question, reply exactly: "I don't know based on the available documents."
  Then, on a new line, say what is missing.
Be concise; use bullet points for lists.

Question: {question}

Sources:
{sources}
"""

NO_ANSWER = "I don't know based on the available documents."


async def ask(question: str, source: str | None = None, top_k: int = 6) -> dict[str, Any]:
    from oapw.knowledge import rag_config
    from oapw.knowledge.rag import get_rag_retriever, order_edges
    cfg = rag_config.get()
    snippets = await get_rag_retriever().retrieve(question, source=source or None, top_k=top_k, answer=True)
    if not snippets:
        answer = NO_ANSWER if cfg.strict_grounding else "Nothing in the knowledge base matches this question."
        _log(cfg, question, source, [], answer)
        return {"answer": answer, "sources": []}
    if cfg.edge_order:
        snippets = order_edges(snippets)
    blocks = "\n\n".join(f"[{i}] {s.title} ({s.source})\n{s.text[:1200]}" for i, s in enumerate(snippets, 1))
    from oapw.team.llm import TeamLLM
    prompt = (_STRICT if cfg.strict_grounding else _PROMPT).format(
        question=question, sources=as_data("knowledge-base", blocks, 9000))
    answer = (await TeamLLM("ask").text(prompt, intent="answer", temperature=cfg.answer_temperature)).strip()
    answer, bad_citations = _check_citations(answer, len(snippets))
    _log(cfg, question, source, snippets, answer)
    out: dict[str, Any] = {"answer": answer,
            "sources": [{"n": i, "title": s.title, "source": s.source, "url": s.url, "score": round(s.score, 3),
                         "file": s.metadata.get("file_path", ""), "text": s.text[:600]}
                        for i, s in enumerate(snippets, 1)]}
    if bad_citations:
        out["unverified_citations"] = bad_citations
    return out


def _check_citations(answer: str, source_count: int) -> tuple[str, list[int]]:
    """Issue #22: grounding is verified, not prompt-only. Citation markers
    pointing outside the provided sources are removed and reported."""
    import re as _re
    bad: list[int] = []

    def sub(m: Any) -> str:
        n = int(m.group(1))
        if 1 <= n <= source_count:
            return m.group(0)
        bad.append(n)
        return ""

    cleaned = _re.sub(r"\[(\d+)\]", sub, answer)
    return cleaned, bad


def _log(cfg: Any, question: str, source: str | None, snippets: list[Any], answer: str) -> None:
    """One line a question (``rag.log_queries``): what was asked, found and answered, for debugging."""
    if not cfg.log_queries:
        return
    try:
        import datetime as dt
        import json
        from pathlib import Path

        from oapw.core.config import get_config
        from oapw.team.ledger import mask_keep_lines
        path = Path(get_config().data_dir) / "logs" / "ask_kb.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Issue #22: rotate at ~1 MB and redact before writing — the log
        # holds full Q&A and must not grow (or leak) forever.
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".jsonl.1"))
        with path.open("a") as f:
            f.write(json.dumps({"when": dt.datetime.now().isoformat(timespec="seconds"),
                                "question": mask_keep_lines(question),
                                "source": source or "", "retrieved": [{"id": s.id, "score": round(s.score, 4)}
                                                                      for s in snippets],
                                "answer": mask_keep_lines(answer)}) + "\n")
    except Exception:
        pass
