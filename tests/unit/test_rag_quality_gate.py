"""RAG quality gate for CI: retrieval on a small made-up corpus must stay above minimum metrics.

The real evaluation set is project data and needs the project's knowledge base and Voyage, so it runs
on the owner's machine (``qa-team kb eval --min recall=0.8 --min refusal=0.8``). This gate runs
everywhere without network or secrets: a fixed corpus about a fictional app, a deterministic local
embedder (hashed words), and the real retriever, keyword index, thresholds and metrics. It catches
changes that break retrieval logic (filters, fusion, thresholds, chunk matching), not model quality.
"""

from __future__ import annotations

import hashlib
import math

import pytest
from oapw.knowledge import evaluate, keyword, rag, rag_config
from oapw.knowledge.evaluate import Question
from oapw.knowledge.vector_store import KnowledgeStore

MIN = {"recall": 0.8, "mrr": 0.7, "hit_rate": 0.9, "refusal": 0.8}

CORPUS = [
    ("jira:ACME-1", "jira", "JIRA ACME-1: Notes field limit. Worker notes are limited to 4000 characters; "
                            "saving longer notes shows the error 'Notes are too long'."),
    ("jira:ACME-2", "jira", "JIRA ACME-2: Badge expiry label. Badges that expire within 14 days show the label "
                            "'Expires Soon' on the worker profile."),
    ("jira:ACME-3", "jira", "JIRA ACME-3: Add isNightShiftEnabled to site settings. The API returns the "
                            "isNightShiftEnabled flag for every site."),
    ("jira:ACME-4", "jira", "JIRA ACME-4: Only admins can delete a project. Other roles get 403 Forbidden "
                            "when they try to delete a project."),
    ("jira:ACME-5", "jira", "JIRA ACME-5: Password reset email. The reset link in the email is valid for "
                            "24 hours and can be used once."),
    ("jira:ACME-6", "jira", "JIRA ACME-6: Timesheet approval. A supervisor approves timesheets weekly; "
                            "approved timesheets are locked."),
    ("confluence:10", "confluence", "# Printer setup. Connect the badge printer over TCP/IP and name it; the "
                                    "name is used when printing badges."),
    ("confluence:11", "confluence", "# Release checklist. Smoke test staging, approve the release, then deploy "
                                    "to production during the weekly window."),
    ("confluence:12", "confluence", "# Visitor badges. Reception assigns a visitor badge by scanning its code "
                                    "and entering the visitor's name."),
    ("code:web:src/notes/NotesForm.tsx#NotesForm", "code",
     "NotesForm component: maxLength 4000 on the notes textarea; shows 'Notes are too long' when exceeded."),
    ("code:api:Projects/DeleteProject.cs#Handler.Handle()", "code",
     "DeleteProject handler: requires the Admin role, otherwise returns 403 Forbidden."),
    ("code:api:Sites/SiteSettings.cs#SiteSettings", "code",
     "SiteSettings model with property isNightShiftEnabled (bool), returned by GET /sites/{id}/settings."),
]

QUESTIONS = [
    Question("g1", "How long can worker notes be?", "factual",
             expected_sources=["jira:ACME-1", "code:web:src/notes/NotesForm.tsx"]),
    Question("g2", "Which label is shown for badges that expire soon?", "factual", expected_sources=["jira:ACME-2"]),
    Question("g3", "isNightShiftEnabled", "exact-term", expected_sources=["jira:ACME-3", "code:api:Sites/SiteSettings.cs"]),
    Question("g4", "Who can delete a project and what do others get?", "multi-hop",
             expected_sources=["jira:ACME-4", "code:api:Projects/DeleteProject.cs"]),
    Question("g5", "How long is the password reset link valid?", "factual", expected_sources=["jira:ACME-5"]),
    Question("g6", "How do I connect the badge printer?", "factual", expected_sources=["confluence:10"]),
    Question("g7", "How does reception assign a visitor badge?", "factual", expected_sources=["confluence:12"]),
    Question("g8", "When are timesheets approved and what happens after approval?", "factual",
             expected_sources=["jira:ACME-6"]),
    Question("o1", "What is the parental leave policy?", "out-of-scope"),
    Question("o2", "Recipe for sourdough bread", "out-of-scope"),
    Question("o3", "Who won the football world cup?", "out-of-scope"),
]


class HashedWords:
    """A deterministic stand-in for an embedding model: hashed word counts, normalised."""

    dims = 512

    def _v(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for w in keyword.words(text):
            v[int(hashlib.blake2b(w.encode(), digest_size=4).hexdigest(), 16) % self.dims] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def embed_documents(self, texts, space):
        return [self._v(t) for t in texts]

    async def embed_query(self, text, space):
        return self._v(text)


@pytest.fixture
async def retriever(tmp_path, monkeypatch):
    monkeypatch.setattr(keyword, "_index", keyword.KeywordIndex(tmp_path / "kw.sqlite3"))
    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=HashedWords())
    await store.add_batch([{"id": i, "text": t, "metadata": {"source": s, "title": i}} for i, s, t in CORPUS])
    return rag.RAGRetriever(store)


async def _measure(retriever, mode: str) -> dict:
    async def retrieve(q, k):
        got = await retriever.retrieve(q.question, top_k=k, answer=mode == "ask")
        return [evaluate.Hit(s.id, s.score, s.source) for s in got]
    return (await evaluate.run(QUESTIONS, retrieve, k=5))["summary"]


async def test_retrieval_stays_above_the_minimums(retriever):
    rag_config.override(hybrid=True, rerank=False, code_scale=1.0)
    agents = await _measure(retriever, "agents")
    ask = await _measure(retriever, "ask")
    for metric in ("recall", "mrr", "hit_rate"):
        assert agents["all"][metric] >= MIN[metric], (metric, agents["all"])
    assert ask["out-of-scope"]["refusal"] >= MIN["refusal"], ask["out-of-scope"]


async def test_keyword_search_does_not_lower_the_metrics(retriever):
    rag_config.override(hybrid=False, rerank=False, code_scale=1.0)
    dense = (await _measure(retriever, "agents"))["all"]
    rag_config.override(hybrid=True)
    mixed = (await _measure(retriever, "agents"))["all"]
    assert mixed["recall"] >= dense["recall"] and mixed["mrr"] >= dense["mrr"] - 0.05
