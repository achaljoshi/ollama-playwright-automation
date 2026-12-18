"""Voyage embedding resilience: transient failures must not drop KB records.

Covers bounded retry with jittered backoff, Retry-After handling, batch
splitting on transient exhaustion, fatal errors not being split, the
add_batch partial-store fallback (one bad record cannot sink its batch), and
the ingest-level contract that a record which still fails counts as an error
(so the incremental sync baseline is preserved — see test_team_phases).
"""

from __future__ import annotations

import pytest
import voyageai.error as verr
from oapw.enterprise.atlassian_client import JiraTicket
from oapw.enterprise.jira_ingest import JiraIngestor
from oapw.knowledge import tickets
from oapw.knowledge.embeddings import EmbeddingError, VoyageEmbeddings
from oapw.knowledge.vector_store import KnowledgeStore


class _Result:
    def __init__(self, n: int) -> None:
        self.embeddings = [[1.0, 0.5, float(i)] for i in range(n)]
        self.total_tokens = 10 * n


class _FakeClient:
    """Scripted Voyage SDK stand-in: ``script`` decides each call's outcome."""

    def __init__(self, script) -> None:
        self.script = script
        self.calls: list[list[str]] = []

    async def embed(self, texts, model=None, input_type=None, truncation=None):
        self.calls.append(list(texts))
        outcome = self.script(list(texts), len(self.calls))
        if isinstance(outcome, Exception):
            raise outcome
        return _Result(len(texts))


def _voyage(client: _FakeClient, sleeps: list[float]) -> VoyageEmbeddings:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    # rand() == 0.5 makes the jitter factor exactly 1.0, so sleeps are the
    # plain exponential ladder unless Retry-After overrides them.
    return VoyageEmbeddings(client=client, sleep=fake_sleep, rand=lambda: 0.5)


async def test_transient_connection_errors_retry_then_succeed():
    sleeps: list[float] = []

    def script(texts, call):
        return verr.APIConnectionError("proxy hiccup") if call <= 2 else None

    client = _FakeClient(script)
    vectors = await _voyage(client, sleeps).embed_documents(["alpha", "beta"], "text")
    assert len(vectors) == 2 and all(vectors)
    assert len(client.calls) == 3
    assert sleeps == [2.0, 4.0]


async def test_retry_after_header_is_honoured():
    sleeps: list[float] = []

    def script(texts, call):
        if call == 1:
            return verr.RateLimitError("too many requests", headers={"Retry-After": "7"})
        return None

    client = _FakeClient(script)
    vectors = await _voyage(client, sleeps).embed_documents(["alpha"], "text")
    assert vectors and len(client.calls) == 2
    assert sleeps == [7.0]                       # Retry-After beats the 2s backoff


async def test_persistent_failure_splits_batch_then_raises():
    sleeps: list[float] = []
    client = _FakeClient(lambda texts, call: verr.APIConnectionError("voyage down"))
    with pytest.raises(EmbeddingError, match="not answering"):
        await _voyage(client, sleeps).embed_documents(["a", "b", "c", "d"], "text")
    sizes = [len(c) for c in client.calls]
    # 8 attempts on the group of 4, then on its first half of 2, then on a
    # single text — splitting happened, retries stayed bounded.
    assert sizes == [4] * 8 + [2] * 8 + [1] * 8


async def test_splitting_isolates_one_bad_text():
    sleeps: list[float] = []

    def script(texts, call):
        # Any request carrying the bad text fails transiently; the rest succeed.
        return verr.ServiceUnavailableError("try again") if any("BAD" in t for t in texts) else None

    client = _FakeClient(script)
    with pytest.raises(EmbeddingError):
        await _voyage(client, sleeps).embed_documents(["ok one", "BAD text", "ok two"], "text")
    # The good texts were still embedded via split calls before the failure surfaced.
    embedded_ok = [c for c in client.calls if c == ["ok one"] or c == ["ok two"]]
    assert embedded_ok


def test_sdk_honours_proxy_environment(monkeypatch):
    # The Voyage SDK ignores proxy env vars (aiohttp, module-global setting
    # only); behind an egress proxy its direct connections die at the TLS
    # handshake. _sdk() must mirror HTTPS_PROXY into voyageai.proxy.
    import voyageai
    monkeypatch.setattr(voyageai, "proxy", None)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("VOYAGE_API_KEY", "test-key")
    VoyageEmbeddings()._sdk()
    assert voyageai.proxy == "http://proxy.example:3128"


async def test_fatal_auth_error_is_not_retried_or_split():
    sleeps: list[float] = []
    client = _FakeClient(lambda texts, call: verr.AuthenticationError("bad key"))
    with pytest.raises(EmbeddingError, match="refused the key"):
        await _voyage(client, sleeps).embed_documents(["a", "b", "c"], "text")
    assert len(client.calls) == 1 and sleeps == []


def _store(tmp_path, monkeypatch, voyage) -> KnowledgeStore:
    monkeypatch.setattr(tickets, "_db_path", lambda: tmp_path / "kb_raw.sqlite3")
    return KnowledgeStore(data_dir=tmp_path, voyage=voyage)


def _doc(doc_id: str, text: str) -> dict:
    return {"id": doc_id, "text": text, "metadata": {"source": "jira", "jira_key": doc_id}}


async def test_add_batch_stores_good_docs_when_one_fails(tmp_path, monkeypatch):
    sleeps: list[float] = []

    def script(texts, call):
        return verr.APIConnectionError("voyage down") if any("BAD" in t for t in texts) else None

    store = _store(tmp_path, monkeypatch, _voyage(_FakeClient(script), sleeps))
    with pytest.raises(EmbeddingError):
        await store.add_batch([_doc("A-1", "alpha body"), _doc("A-2", "BAD body"),
                               _doc("A-3", "gamma body")])
    ids = set(store._get_collection().get(include=[])["ids"])
    assert ids == {"A-1", "A-3"}                 # successes stored despite the failure


class _FakeJira:
    def __init__(self, issues: list[JiraTicket]) -> None:
        self.issues = issues

    async def _iter_jira_pages(self, jql, page_size=100, fields=None):
        yield [{"key": t.key} for t in self.issues]

    def _parse_jira_issue(self, issue):
        return next(t for t in self.issues if t.key == issue["key"])

    async def list_jira_keys(self, jql):
        return {t.key for t in self.issues}


def _ticket(key: str, body: str) -> JiraTicket:
    return JiraTicket(id=key, key=key, summary=f"Summary {key}", description=body,
                      status="Open", issue_type="Story", priority="High", components=[],
                      labels=[], acceptance_criteria="", url=f"https://x/browse/{key}",
                      description_md=body)


async def test_record_that_still_fails_counts_as_error(tmp_path, monkeypatch):
    sleeps: list[float] = []

    def script(texts, call):
        return verr.APIConnectionError("voyage down") if any("BAD" in t for t in texts) else None

    store = _store(tmp_path, monkeypatch, _voyage(_FakeClient(script), sleeps))
    ingestor = JiraIngestor(
        client=_FakeJira([_ticket("A-1", "alpha body"), _ticket("A-2", "BAD body")]), store=store)
    r = await ingestor.ingest_query("project = A", connector_id="jira-1")
    # The failure is counted, so connectors.sync marks the run incomplete
    # (summary complete = fetch-complete and zero errors) and the incremental
    # baseline stays put; the good ticket is indexed.
    assert r.errors == 1 and r.added == 1
    ids = set(store._get_collection().get(include=[])["ids"])
    assert any(i.startswith("jira:A-1") or "A-1" in i for i in ids)
    assert not any("A-2" in i for i in ids)
