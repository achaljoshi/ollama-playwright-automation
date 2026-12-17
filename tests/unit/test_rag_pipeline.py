"""Retrieval improvements: settings, Markdown conversion, secret removal, chunking, keyword search,
reranking, one result per parent, neighbouring chunks, context order, Ask the KB grounding and logging."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from oapw.knowledge import keyword, rag, rag_config, tickets
from oapw.knowledge.text_prep import adf_to_markdown, html_to_markdown, redact_secrets
from oapw.knowledge.vector_store import KnowledgeStore, SearchResult


@pytest.fixture(autouse=True)
def _keyword_index(monkeypatch, tmp_path):
    """conftest gives each test its own home and every improvement off; tests switch on what they test."""
    monkeypatch.setattr(keyword, "_index", keyword.KeywordIndex(tmp_path / "kw.sqlite3"))


# ── Settings ──────────────────────────────────────────────────────────────────

def test_settings_come_from_defaults_file_env_and_overrides(monkeypatch):
    from oapw.project import home
    rag_config.reset()
    assert rag_config.get().hybrid is True and rag_config.get().multi_query is False      # measured defaults
    (home() / "settings.json").write_text(json.dumps({"rag": {"hybrid": False, "chunk_tokens": "800", "bogus": 1}}))
    assert rag_config.get().hybrid is False and rag_config.get().chunk_tokens == 800
    monkeypatch.setenv("OAPW_RAG_HYBRID", "on")
    assert rag_config.get().hybrid is True
    rag_config.override(hybrid="no", min_score="0.4")
    assert rag_config.get().hybrid is False and rag_config.get().min_score == 0.4
    with pytest.raises(ValueError):
        rag_config.override(nope=1)
    with pytest.raises(ValueError):
        rag_config.override(rerank="maybe")


# ── Text preparation ──────────────────────────────────────────────────────────

def test_jira_document_format_becomes_markdown():
    adf = {"type": "doc", "content": [
        {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Rules"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Notes are limited."}]},
        {"type": "bulletList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "max 4000"}]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": "field "}, {"type": "text", "text": "noteText", "marks": [{"type": "code"}]}]}]}]},
        {"type": "table", "content": [
            {"type": "tableRow", "content": [{"type": "tableHeader", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Role"}]}]},
                                             {"type": "tableHeader", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Can edit"}]}]}]},
            {"type": "tableRow", "content": [{"type": "tableCell", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Admin"}]}]},
                                             {"type": "tableCell", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "yes"}]}]}]}]}]}
    md = adf_to_markdown(adf)
    assert "## Rules" in md and "- max 4000" in md and "`noteText`" in md
    assert "| Role | Can edit |" in md and "| Admin | yes |" in md
    assert adf_to_markdown("plain text") == "plain text"


def test_confluence_html_becomes_markdown_with_entities_decoded():
    html = ("<h1>Setup</h1><p>Step one &rarr; step two&nbsp;&mdash; done</p><ul><li>first</li><li>second</li></ul>"
            "<table><tr><th>Name</th><th>Value</th></tr><tr><td>limit</td><td>4000</td></tr></table>"
            "<ac:structured-macro><ac:parameter ac:name='x'>hidden</ac:parameter><ac:rich-text-body>"
            "<p>kept</p></ac:rich-text-body></ac:structured-macro><script>bad()</script>")
    md = html_to_markdown(html)
    assert md.startswith("# Setup") and "Step one → step two — done" in md
    assert "- first" in md and "| Name | Value |" in md and "| limit | 4000 |" in md
    assert "kept" in md and "hidden" not in md and "bad()" not in md and "&" not in md


def test_secrets_are_removed_but_ordinary_text_is_not():
    text = ("Login qa.user+1@example.com /Secret@123 on staging. Password: hunter22. "
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz. key AKIAABCDEFGHIJKLMNOP. "
            "The password is required. Status Pass Pass. Contact help@example.com for access.")
    out = redact_secrets(text)
    for secret in ("Secret@123", "hunter22", "abcdefghijklmnopqrstuvwxyz", "AKIAABCDEFGHIJKLMNOP"):
        assert secret not in out
    assert "qa.user+1@example.com / [redacted]" in out
    assert "The password is required." in out and "Status Pass Pass." in out and "help@example.com for access" in out


# ── Tickets and pages: copies and chunks ──────────────────────────────────────

def _ticket(desc_md: str, key: str = "ABC-1"):
    return NS(key=key, summary="Notes limit", issue_type="Story", status="Done", priority="Major",
              components=["Web"], labels=["ui"], url=f"https://example.atlassian.net/browse/{key}",
              description=desc_md.replace("#", ""), acceptance_criteria="", description_md=desc_md, updated="2026-01-02")


def test_a_long_ticket_becomes_section_chunks_each_with_its_header():
    body = "## Background\n\n" + ("Notes matter. " * 400) + "\n\n## Rules\n\nMax 4000 characters. Login a@b.co / Pw12345"
    record = tickets.jira_record(_ticket(body))
    cfg = rag_config.RagConfig(chunk_tickets=True, chunk_tokens=300, redact_secrets=True)
    got = tickets.entries(record, cfg)
    assert len(got) > 3
    assert got[0]["id"] == "jira:ABC-1" and got[1]["id"] == "jira:ABC-1#2"
    assert all(e["text"].startswith("JIRA ABC-1: Notes limit\nType: Story") for e in got)
    assert all(e["metadata"]["parent"] == "jira:ABC-1" and e["metadata"]["chunks"] == len(got) for e in got)
    assert any("Section: Rules" in e["text"] and "Max 4000" in e["text"] for e in got)
    assert not any("Pw12345" in e["text"] for e in got)
    assert all(len(e["text"]) <= 300 * 4 + 50 for e in got)
    old = tickets.entries(record, rag_config.RagConfig(chunk_tickets=False))
    assert len(old) == 1 and old[0]["id"] == "jira:ABC-1" and "Description:" in old[0]["text"]


def test_empty_pages_are_not_indexed_and_titles_are_decoded():
    page = NS(id="9", title="Policy &amp; Examples", space_key="QA", body="", body_md="", url="u", version=1,
              last_modified="", author="", labels=[])
    record = tickets.confluence_record(page)
    assert record.header == "# Policy & Examples" and record.metadata["title"] == "Policy & Examples"
    assert tickets.entries(record, rag_config.RagConfig(chunk_tickets=True)) == []
    assert tickets.entries(record, rag_config.RagConfig(chunk_tickets=False)) == []


def test_a_page_record_and_its_entries():
    page = NS(id="123", title="Notes", space_key="QA", body="flat", body_md="# Notes\n\nShort page.",
              url="https://example.atlassian.net/wiki/x", version=3, last_modified="2026-01-01", author="A", labels=["x"])
    got = tickets.entries(tickets.confluence_record(page), rag_config.RagConfig(chunk_tickets=True))
    assert [e["id"] for e in got] == ["confluence:123"]
    assert got[0]["metadata"]["confluence_id"] == "123" and "Short page." in got[0]["text"]


class _Voyage:
    def __init__(self):
        self.calls = []

    async def embed_documents(self, texts, space):
        self.calls.append(len(texts))
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]

    async def embed_query(self, text, space):
        return [1.0, 1.0, 0.5]


async def test_indexing_replaces_old_entries_and_keeps_a_full_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(tickets, "_db_path", lambda: tmp_path / "raw.sqlite3")
    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=_Voyage())
    long = "## A\n\n" + ("alpha " * 900)
    cfg = rag_config.RagConfig(chunk_tickets=True, chunk_tokens=300, redact_secrets=True)
    n = await tickets.index(store, [tickets.jira_record(_ticket(long))], cfg)
    assert n > 2 and store._part("text").count() == n
    await tickets.index(store, [tickets.jira_record(_ticket("## A\n\nshort now"))], cfg)
    assert store._part("text").get(where={"jira_key": "ABC-1"}, include=[])["ids"] == ["jira:ABC-1"]
    assert tickets.count() == {"jira": 1}
    assert "short now" in tickets.ticket_text("ABC-1")
    again = await tickets.rechunk(store, rag_config.RagConfig(chunk_tickets=False))
    assert again == 1


# ── Keyword search and hybrid scoring ─────────────────────────────────────────

def test_keyword_index_scores_rare_words_and_filters(tmp_path):
    index = keyword.KeywordIndex(tmp_path / "k.sqlite3")
    index.upsert("c", ["a", "b", "c"], ["isDailyCumulativeRequestEnabled added to addresses",
                                        "project addresses list", "project settings page"])
    assert [i for i, _ in index.search("c", "Where was isDailyCumulativeRequestEnabled added?")][0] == "a"
    terms = keyword.words("where was isDailyCumulativeRequestEnabled added project")
    idf = index.idf("c", terms)
    assert keyword.coverage("isDailyCumulativeRequestEnabled", terms, idf) > keyword.coverage("project", terms, idf)
    assert keyword.matches_where({"source": "jira", "issue_type": "Bug"}, {"$and": [{"source": "jira"}, {"issue_type": {"$in": ["Bug"]}}]})
    assert not keyword.matches_where({"source": "code"}, {"source": {"$ne": "code"}})
    assert index.search("c", "the of and") == []


async def test_hybrid_search_finds_an_exact_term_that_similarity_misses(tmp_path):
    class Far(_Voyage):
        async def embed_documents(self, texts, space):
            return [[0.0, 1.0, 0.0] if "isDaily" in t else [0.3, 1.0, 0.0] for t in texts]

        async def embed_query(self, text, space):
            return [1.0, 0.0, 0.0]

    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=Far())
    docs = [{"id": "jira:ABC-1", "text": "Add isDailyCumulativeRequestEnabled to badge printing locations",
             "metadata": {"source": "jira"}}] + [
            {"id": f"jira:ABC-{i}", "text": f"unrelated ticket {i} about badges", "metadata": {"source": "jira"}}
            for i in range(2, 12)]
    await store.add_batch(docs)
    plain = await store.search("isDailyCumulativeRequestEnabled", top_k=3, where={"source": "jira"})
    assert "jira:ABC-1" not in [h.id for h in plain]
    rag_config.override(hybrid=True)
    mixed = await store.search("isDailyCumulativeRequestEnabled", top_k=3, where={"source": "jira"})
    assert mixed[0].id == "jira:ABC-1" and mixed[0].score >= 0.4


# ── Retriever: rerank, parents, neighbours, order ─────────────────────────────

class _Store:
    def __init__(self, results, docs=None):
        self.results, self.docs = results, docs or {}

    async def search(self, query, top_k=5, where=None):
        return [SearchResult(id=r.id, text=r.text, metadata=dict(r.metadata), distance=r.distance) for r in self.results][:top_k]

    def _get_collection(self):
        docs = self.docs

        class Col:
            def get(self, ids, include):
                have = [i for i in ids if i in docs]
                return {"ids": have, "documents": [docs[i] for i in have]}
        return Col()


def _r(id_, text, score, **meta):
    return SearchResult(id=id_, text=text, metadata={"source": "jira", **meta}, distance=1 - score)


async def test_rerank_reorders_and_sets_the_answer_threshold(monkeypatch):
    store = _Store([_r("jira:A-1", "weak", 0.6), _r("jira:A-2", "strong", 0.5), _r("jira:A-3", "noise", 0.45)])

    class SDK:
        async def rerank(self, query, documents, model, truncation):
            scores = {"weak": 0.35, "strong": 0.9, "noise": 0.1}
            return NS(results=[NS(index=i, relevance_score=scores[d]) for i, d in enumerate(documents)], total_tokens=9)

    monkeypatch.setattr("oapw.knowledge.embeddings.get_voyage", lambda: NS(_sdk=lambda: SDK(), tokens=0))
    monkeypatch.setattr("oapw.knowledge.embeddings.voyage_key", lambda: "test-key")
    rag_config.override(rerank=True)
    got = await rag.RAGRetriever(store).retrieve("q", top_k=3)
    assert [s.id for s in got] == ["jira:A-2", "jira:A-1"]           # noise below 0.3
    answer = await rag.RAGRetriever(store).retrieve("q", top_k=3, answer=True)
    assert [s.id for s in answer] == ["jira:A-2"]                     # Ask the KB: 0.5


async def test_reranker_failure_keeps_search_order(monkeypatch):
    store = _Store([_r("jira:A-1", "x", 0.6), _r("jira:A-2", "y", 0.5)])

    def broken():
        raise RuntimeError("down")
    monkeypatch.setattr("oapw.knowledge.embeddings.get_voyage", broken)
    monkeypatch.setattr("oapw.knowledge.embeddings.voyage_key", lambda: "test-key")
    rag_config.override(rerank=True)
    assert [s.id for s in await rag.RAGRetriever(store).retrieve("q", top_k=2)] == ["jira:A-1", "jira:A-2"]


async def test_refusal_threshold_judges_the_weighted_score():
    # Ask mode with reranker thresholds (0.5): a 2-year-old Confluence page whose raw
    # 0.51 weights to ~0.35 must be refused, while a linked Jira ticket at raw 0.45
    # (boosted to 0.54) must be kept. No returned snippet may sit below the threshold.
    old_page = _r("confluence:9", "old policy", 0.51, source="confluence", last_modified="2023-01-01")
    linked = _r("jira:A-1", "the linked ticket", 0.45, jira_id="A-1")
    store = _Store([old_page, linked])
    rag_config.override(rerank=False)
    got = await rag.RAGRetriever(store).retrieve("q", top_k=5, min_score=0.5, linked_jira=["A-1"], answer=True)
    assert [s.id for s in got] == ["jira:A-1"]
    assert all(s.score >= 0.5 for s in got)
    # Without the link boost the same ticket is below the line and refused too.
    got = await rag.RAGRetriever(store).retrieve("q", top_k=5, min_score=0.5, answer=True)
    assert got == []


async def test_reranker_failure_keeps_dense_thresholds_and_logs(monkeypatch, caplog):
    # A dense 0.4 hit in Ask mode: dense ask threshold is 0.2, reranker threshold 0.5.
    # When reranking fails the dense threshold must apply, so the hit is returned —
    # exactly as with rerank=False — and the fallback is logged, not silent.
    store = _Store([_r("jira:A-1", "relevant text hit", 0.4)])

    def broken():
        raise RuntimeError("voyage down")
    monkeypatch.setattr("oapw.knowledge.embeddings.get_voyage", broken)
    monkeypatch.setattr("oapw.knowledge.embeddings.voyage_key", lambda: "test-key")
    rag_config.override(rerank=True)
    with caplog.at_level("WARNING", logger="oapw.knowledge.rag"):
        got = await rag.RAGRetriever(store).retrieve("q", top_k=3, answer=True)
    assert [s.id for s in got] == ["jira:A-1"]
    assert any("rerank failed" in r.message for r in caplog.records)
    rag_config.override(rerank=False)
    assert [s.id for s in await rag.RAGRetriever(store).retrieve("q", top_k=3, answer=True)] == ["jira:A-1"]


async def test_no_voyage_key_means_no_rerank_thresholds(monkeypatch, caplog):
    # Pure-Ollama installs have no Voyage key: rerank must not swap thresholds in.
    store = _Store([_r("jira:A-1", "relevant text hit", 0.4)])
    monkeypatch.setattr("oapw.knowledge.embeddings.voyage_key", lambda: "")
    rag_config.override(rerank=True)
    with caplog.at_level("WARNING", logger="oapw.knowledge.rag"):
        got = await rag.RAGRetriever(store).retrieve("q", top_k=3, answer=True)
    assert [s.id for s in got] == ["jira:A-1"]
    assert any("no Voyage key" in r.message for r in caplog.records)


async def test_one_chunk_per_parent_and_neighbours():
    meta = {"parent": "jira:A-1", "chunks": 3}
    store = _Store([_r("jira:A-1#2", "H\n\nmiddle", 0.9, chunk=2, **meta), _r("jira:A-1", "H\n\nfirst", 0.8, chunk=1, **meta),
                    _r("jira:B-1", "H2\n\nother", 0.7)],
                   docs={"jira:A-1": "H\n\nfirst", "jira:A-1#3": "H\n\nlast"})
    rag_config.override(one_per_parent=True, expand_parent=True)
    got = await rag.RAGRetriever(store).retrieve("q", top_k=3)
    assert [s.id for s in got] == ["jira:A-1#2", "jira:B-1"]
    assert got[0].text == "H\n\n…\n\nfirst\n\n…\n\nmiddle\n\n…\n\nlast"


def test_strongest_sources_go_first_and_last():
    items = [NS(score=s, n=s) for s in (0.9, 0.8, 0.7, 0.6, 0.5)]
    assert [i.score for i in rag.order_edges(items)] == [0.9, 0.7, 0.5, 0.6, 0.8]


# ── Ask the KB ────────────────────────────────────────────────────────────────

async def test_ask_refuses_without_sources_and_logs(monkeypatch, tmp_path):
    from oapw.core import config
    from oapw.team import ask
    monkeypatch.setattr(config.get_config(), "data_dir", tmp_path, raising=False)

    class Empty:
        async def retrieve(self, *a, **k):
            return []
    monkeypatch.setattr("oapw.knowledge.rag.get_rag_retriever", lambda: Empty())
    rag_config.override(strict_grounding=True, log_queries=True)
    out = await ask.ask("What is the parental leave policy?")
    assert out == {"answer": ask.NO_ANSWER, "sources": []}
    line = json.loads((tmp_path / "logs" / "ask_kb.jsonl").read_text().splitlines()[-1])
    assert line["question"].startswith("What is") and line["retrieved"] == [] and line["answer"] == ask.NO_ANSWER


async def test_ask_uses_the_strict_prompt_and_answer_temperature(monkeypatch):
    from oapw.knowledge.rag import KnowledgeSnippet
    from oapw.team import ask

    class One:
        async def retrieve(self, *a, **k):
            assert k.get("answer") is True
            return [KnowledgeSnippet("jira:A-1", "Notes max 4000", "jira", "A-1", "", 0.9, {})]
    seen = {}

    class LLM:
        def __init__(self, *a, **k):
            pass

        async def text(self, prompt, intent="", temperature=0.1):
            seen.update(prompt=prompt, temperature=temperature)
            return "Notes are limited to 4000 characters [1]."
    monkeypatch.setattr("oapw.knowledge.rag.get_rag_retriever", lambda: One())
    monkeypatch.setattr("oapw.team.llm.TeamLLM", LLM)
    rag_config.override(strict_grounding=True, answer_temperature=0.0)
    out = await ask.ask("Note limit?")
    assert "I don't know based on the available documents." in seen["prompt"] and seen["temperature"] == 0.0
    assert out["sources"][0]["n"] == 1
