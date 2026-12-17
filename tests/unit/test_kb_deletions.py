"""Issue #6: deletions at the source must propagate to the knowledge base.

Covers Jira/Confluence reconciliation (vector store, FTS, raw copies), the
mid-fetch-error guard, code-sync ghost chunks (renamed symbols, deleted files,
shrunk multi-part functions), diff-failure full syncs, SHA advancement only on
clean syncs, and durable (non-TTL) sync state.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from oapw.enterprise.atlassian_client import ConfluencePage, JiraTicket
from oapw.enterprise.code_ingest import CodeIngestor, RepoConfig
from oapw.enterprise.confluence_ingest import ConfluenceIngestor
from oapw.enterprise.jira_ingest import JiraIngestor
from oapw.knowledge import keyword, tickets
from oapw.knowledge.vector_store import KnowledgeStore


class _Voyage:
    tokens = 0

    async def embed_documents(self, texts, kind="text"):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]

    async def embed_query(self, text, kind="text"):
        return [1.0, 1.0, 0.5]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(tickets, "_db_path", lambda: tmp_path / "kb_raw.sqlite3")
    return KnowledgeStore(data_dir=tmp_path, voyage=_Voyage())


def _ticket(key: str, body: str) -> JiraTicket:
    return JiraTicket(id=key, key=key, summary=f"Summary {key}", description=body,
                      status="Open", issue_type="Story", priority="High", components=[],
                      labels=[], acceptance_criteria="", url=f"https://x/browse/{key}",
                      description_md=body)


class _FakeJira:
    """Pages of issue dicts; ``fail_after`` simulates a mid-fetch error."""

    def __init__(self, issues: list[JiraTicket], fail_after: int | None = None):
        self.issues = issues
        self.fail_after = fail_after

    async def _iter_jira_pages(self, jql, page_size=100, fields=None):
        page = [{"key": t.key} for t in self.issues]
        if self.fail_after is not None:
            yield page[: self.fail_after]
            raise RuntimeError("connection dropped mid-fetch")
        yield page

    def _parse_jira_issue(self, issue):
        return next(t for t in self.issues if t.key == issue["key"])

    async def list_jira_keys(self, jql):
        return {t.key for t in self.issues}


def _ids(store, where):
    return store._get_collection().get(where=where, include=[])["ids"]


async def test_deleted_jira_ticket_disappears_everywhere(store):
    ingestor = JiraIngestor(client=_FakeJira([_ticket("A-1", "alpha body"), _ticket("A-2", "ghostword body")]),
                            store=store)
    r = await ingestor.ingest_query("project = A", reconcile=True, connector_id="jira-1")
    assert r.complete and r.deleted == 0
    assert _ids(store, {"jira_key": "A-2"})

    # A-2 is deleted in Jira; the next sync must remove it from search, browse,
    # the FTS index and the raw store.
    ingestor._client = _FakeJira([_ticket("A-1", "alpha body")])
    r = await ingestor.ingest_query("project = A", reconcile=True, connector_id="jira-1")
    assert r.deleted >= 1
    assert _ids(store, {"jira_key": "A-2"}) == []
    assert await store.search("ghostword", where={"jira_key": "A-2"}) == []
    assert tickets.get_record("jira:A-2") is None
    # rechunk must not resurrect the deleted ticket
    await tickets.rechunk(store)
    assert _ids(store, {"jira_key": "A-2"}) == []


async def test_mid_fetch_error_deletes_nothing(store):
    ingestor = JiraIngestor(client=_FakeJira([_ticket("A-1", "alpha"), _ticket("A-2", "beta")]), store=store)
    await ingestor.ingest_query("project = A", reconcile=True, connector_id="jira-1")
    ingestor._client = _FakeJira([_ticket("A-1", "alpha"), _ticket("A-2", "beta")], fail_after=1)
    r = await ingestor.ingest_query("project = A", reconcile=True, connector_id="jira-1")
    assert not r.complete and r.deleted == 0
    assert _ids(store, {"jira_key": "A-2"})


async def test_incremental_sync_reconciles_against_full_listing(store):
    ingestor = JiraIngestor(client=_FakeJira([_ticket("A-1", "alpha"), _ticket("A-2", "beta")]), store=store)
    await ingestor.ingest_query("project = A", reconcile=True, connector_id="jira-1")
    # Incremental fetch returns only A-1 (recently updated); A-2 was deleted, so the
    # full key listing no longer contains it.
    ingestor._client = _FakeJira([_ticket("A-1", "alpha v2")])
    r = await ingestor.ingest_query("project = A AND updated >= '2026-12-01'", reconcile=True,
                                    reconcile_jql="project = A", connector_id="jira-1")
    assert r.deleted >= 1
    assert _ids(store, {"jira_key": "A-2"}) == []


def _page(pid: str, body: str) -> ConfluencePage:
    return ConfluencePage(id=pid, title=f"Page {pid}", space_key="QA", body=body, url=f"https://x/{pid}",
                          version=1, last_modified="2026-01-01T00:00:00.000Z", author="A", body_md=body)


class _FakeConfluence:
    def __init__(self, pages):
        self.pages = pages

    async def search_confluence(self, cql, max_results=20, page_size=25):
        return list(self.pages)


async def test_deleted_confluence_page_disappears(store):
    ingestor = ConfluenceIngestor(client=_FakeConfluence([_page("1", "keep me"), _page("2", "delete me")]),
                                  store=store)
    await ingestor.ingest_query("space = QA", max_results=0, reconcile=True, connector_id="conf-1")
    assert _ids(store, {"confluence_id": "2"})
    ingestor._client = _FakeConfluence([_page("1", "keep me")])
    r = await ingestor.ingest_query("space = QA", max_results=0, reconcile=True, connector_id="conf-1")
    assert r.deleted >= 1
    assert _ids(store, {"confluence_id": "2"}) == []
    assert tickets.get_record("confluence:2") is None


async def test_keyword_rows_are_deleted_with_their_chunks(store):
    index = keyword.get_index()
    index.upsert("kb_text_voyage", ["doc:1"], ["ghostword appears here"])
    assert index.size("kb_text_voyage") == 1
    assert store.split  # the Voyage test double puts the store in split layout
    store.delete_ids(["doc:1"])
    assert index.size("kb_text_voyage") == 0


async def test_reconcile_documents_removes_unlisted_files(store, monkeypatch):
    from oapw.knowledge import documents
    monkeypatch.setattr("oapw.knowledge.vector_store.get_knowledge_store", lambda: store)
    await store.add_batch([
        {"id": "document:k1:1", "text": "keep", "metadata": {"source": "document", "doc_key": "k1",
                                                            "file_name": "keep.txt", "connector": "up-1"}},
        {"id": "document:k2:1", "text": "gone", "metadata": {"source": "document", "doc_key": "k2",
                                                            "file_name": "gone.txt", "connector": "up-1"}},
        {"id": "document:k3:1", "text": "other", "metadata": {"source": "document", "doc_key": "k3",
                                                             "file_name": "other.txt", "connector": "up-2"}},
    ])
    removed = documents.reconcile_documents("document", {"keep.txt"}, connector_id="up-1")
    assert removed == 1
    assert _ids(store, {"doc_key": "k2"}) == []
    assert _ids(store, {"doc_key": "k1"}) and _ids(store, {"doc_key": "k3"})
    # An empty listing is an accident, not a deletion: nothing more is removed.
    assert documents.reconcile_documents("document", set(), connector_id="up-1") == 0


# ── Code sync ────────────────────────────────────────────────────────────────

def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    return repo


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo_cfg(repo: Path) -> RepoConfig:
    return RepoConfig(url="https://example.invalid/demo.git", branch="main", name="demo", local_path=repo)


def _code_ids(store):
    return sorted(_ids(store, {"repo_name": "demo"}))


async def test_code_sync_removes_renamed_symbols_and_deleted_files(store, git_repo):
    (git_repo / "a.py").write_text("def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n")
    (git_repo / "b.py").write_text("def gamma():\n    return 3\n")
    _commit(git_repo, "v1")
    ingestor = CodeIngestor(store=store)
    r = await ingestor.sync_repo(_repo_cfg(git_repo))
    assert r.errors == 0 and r.full_sync
    ids = _code_ids(store)
    assert any("#beta" in i for i in ids) and any("b.py" in i for i in ids)

    (git_repo / "a.py").write_text("def alpha():\n    return 1\n\n\ndef beta_v2():\n    return 2\n")
    (git_repo / "b.py").unlink()
    _commit(git_repo, "v2")
    r = await ingestor.sync_repo(_repo_cfg(git_repo))
    assert r.errors == 0 and not r.full_sync and r.chunks_deleted > 0
    ids = _code_ids(store)
    assert not any(i.endswith("#beta") for i in ids)
    assert any("#beta_v2" in i for i in ids)
    assert not any("b.py" in i for i in ids)


async def test_shrunk_multipart_function_loses_its_later_parts(store, git_repo):
    long_body = "\n".join(f"    x{i} = {i}  # filler line to stretch the function body" for i in range(60))
    (git_repo / "big.py").write_text(f"def big():\n{long_body}\n    return x0\n")
    _commit(git_repo, "v1")
    ingestor = CodeIngestor(store=store)
    await ingestor.sync_repo(_repo_cfg(git_repo))
    assert any("@2" in i for i in _code_ids(store))

    (git_repo / "big.py").write_text("def big():\n    return 0\n")
    _commit(git_repo, "v2")
    r = await ingestor.sync_repo(_repo_cfg(git_repo))
    assert r.errors == 0
    assert not any("@" in i for i in _code_ids(store))


async def test_failed_diff_falls_back_to_full_sync(store, git_repo):
    (git_repo / "a.py").write_text("def alpha():\n    return 1\n")
    _commit(git_repo, "v1")
    ingestor = CodeIngestor(store=store)
    cfg = _repo_cfg(git_repo)
    await ingestor.sync_repo(cfg)
    # Simulate rewritten history: the stored SHA no longer exists.
    ingestor._set_last_sha(cfg, "0" * 40)
    (git_repo / "a.py").write_text("def alpha():\n    return 1\n\n\ndef omega():\n    return 9\n")
    head = _commit(git_repo, "v2 rewritten")
    r = await ingestor.sync_repo(cfg)
    assert r.errors == 0 and r.full_sync
    assert any("#omega" in i for i in _code_ids(store))
    assert ingestor._get_last_sha(cfg) == head


async def test_embedding_failure_keeps_sha_and_old_chunks(store, git_repo, monkeypatch):
    (git_repo / "a.py").write_text("def alpha():\n    return 1\n")
    sha1 = _commit(git_repo, "v1")
    ingestor = CodeIngestor(store=store)
    cfg = _repo_cfg(git_repo)
    await ingestor.sync_repo(cfg)
    assert ingestor._get_last_sha(cfg) == sha1

    async def broken_add_batch(docs):
        raise RuntimeError("embedding service down")

    async def broken_add(doc_id, text, metadata):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(store, "add_batch", broken_add_batch)
    monkeypatch.setattr(store, "add", broken_add)
    (git_repo / "a.py").write_text("def alpha():\n    return 2\n")
    _commit(git_repo, "v2")
    r = await ingestor.sync_repo(cfg)
    assert r.errors > 0
    assert ingestor._get_last_sha(cfg) == sha1  # not advanced: next sync retries
    assert any("#alpha" in i for i in _code_ids(store))  # old chunks survive


async def test_sync_state_survives_cache_loss(store, git_repo):
    (git_repo / "a.py").write_text("def alpha():\n    return 1\n")
    sha1 = _commit(git_repo, "v1")
    ingestor = CodeIngestor(store=store)
    cfg = _repo_cfg(git_repo)
    await ingestor.sync_repo(cfg)
    # 31 idle days would expire a TTL cache entry; durable state must not care.
    class _EmptyCache:
        def get_llm(self, key):
            return None

        def set_llm(self, key, value):
            pass

    fresh = CodeIngestor(store=store, cache=_EmptyCache())
    assert fresh._get_last_sha(cfg) == sha1
    r = await fresh.sync_repo(cfg)
    assert not r.full_sync and r.files_indexed == 0  # incremental no-op, not a full re-index
