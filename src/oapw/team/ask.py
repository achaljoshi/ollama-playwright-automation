"""Ask the knowledge base — a question answered only from the project's KB, with numbered citations.

Useful for QA every day: "what should happen when a worker's licence expires?", "which roles can
delete a job?", "what does the API return for a duplicate email?".
"""

from __future__ import annotations

from typing import Any

from oapw.core.ollama_client import get_ollama_client
from oapw.team.llm import DATA_RULE, as_data

_PROMPT = """Answer the question using ONLY the numbered sources. Cite sources like [1] or [2][3] after each claim.
If the sources do not answer it, say so and say what is missing. Be concise; use bullet points for lists.

Question: {question}

Sources:
{sources}
"""


async def ask(question: str, source: str | None = None, top_k: int = 6) -> dict[str, Any]:
    from oapw.knowledge.rag import get_rag_retriever
    snippets = await get_rag_retriever().retrieve(question, source=source or None, top_k=top_k, min_score=0.2)
    if not snippets:
        return {"answer": "Nothing in the knowledge base matches this question.", "sources": []}
    blocks = "\n\n".join(f"[{i}] {s.title} ({s.source})\n{s.text[:1200]}" for i, s in enumerate(snippets, 1))
    answer = await get_ollama_client().generate(
        prompt=_PROMPT.format(question=question, sources=as_data("knowledge-base", blocks, 9000)),
        system=DATA_RULE, temperature=0.1, num_ctx=8192)
    return {"answer": answer.strip(),
            "sources": [{"n": i, "title": s.title, "source": s.source, "url": s.url, "score": round(s.score, 3),
                         "file": s.metadata.get("file_path", ""), "text": s.text[:600]}
                        for i, s in enumerate(snippets, 1)]}
