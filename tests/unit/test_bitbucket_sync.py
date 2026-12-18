"""Bitbucket Cloud sync: mocked REST API, mirror writes, unchanged-commit skip."""

from __future__ import annotations

import json

import httpx
import pytest
from oapw.enterprise import bitbucket_sync
from oapw.enterprise.bitbucket_sync import (
    BitbucketClient,
    BitbucketSyncError,
    config_from_connector,
)
from oapw.enterprise.code_ingest import SyncResult
from oapw.project import profile

FILES = {
    "src/app.py": b"def main():\n    return 1\n",
    "src/util.py": b"def helper():\n    return 2\n",
    "README.md": b"# Demo\n",
    "node_modules/pkg/index.js": b"vendored\n",
    "assets/logo.png": b"\x89PNG",
    "big.py": b"x" * 2_100_000,
}
HEAD = "abc123def456"


def make_handler(seen_auth: list[str], head: str = HEAD):
    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        path = request.url.path
        if path == "/2.0/repositories/acme":
            if "page=2" in str(request.url):
                return httpx.Response(200, json={"values": [{"slug": "web"}]})
            return httpx.Response(200, json={
                "values": [{"slug": "api"}],
                "next": "https://api.bitbucket.org/2.0/repositories/acme?page=2",
            })
        if path == "/2.0/repositories/acme/api/refs/branches/main":
            return httpx.Response(200, json={"target": {"hash": head}})
        if path == f"/2.0/repositories/acme/api/src/{head}/":
            return httpx.Response(200, json={"values": [
                {"type": "commit_directory", "path": "src"},
                {"type": "commit_directory", "path": "node_modules"},
                {"type": "commit_directory", "path": "assets"},
                {"type": "commit_file", "path": "README.md", "size": len(FILES["README.md"])},
                {"type": "commit_file", "path": "big.py", "size": len(FILES["big.py"])},
            ]})
        if path == f"/2.0/repositories/acme/api/src/{head}/src/":
            return httpx.Response(200, json={"values": [
                {"type": "commit_file", "path": "src/app.py", "size": len(FILES["src/app.py"])},
                {"type": "commit_file", "path": "src/util.py", "size": len(FILES["src/util.py"])},
            ]})
        if path == f"/2.0/repositories/acme/api/src/{head}/assets/":
            return httpx.Response(200, json={"values": [
                {"type": "commit_file", "path": "assets/logo.png", "size": 4}]})
        prefix = f"/2.0/repositories/acme/api/src/{head}/"
        if path.startswith(prefix) and path[len(prefix):] in FILES:
            return httpx.Response(200, content=FILES[path[len(prefix):]])
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return handler


class FakeIngestor:
    def __init__(self, indexed: str | None = None):
        self.calls = []
        self._indexed = indexed

    def indexed_sha(self, repo):
        return self._indexed

    async def sync_repo(self, repo):
        self.calls.append(repo)
        return SyncResult(repo_name=repo.name, files_indexed=3, chunks_added=9, sha=repo.local_sha)

    async def sync_files(self, repo, local, changed, deleted, new_sha):
        self.calls.append(repo)
        self.changed = changed
        self.deleted = deleted
        return SyncResult(repo_name=repo.name, files_indexed=len(changed),
                          chunks_added=2 * len(changed), sha=new_sha)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    return tmp_path


def make_project() -> profile.Project:
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket",
                                   settings={"workspace": "acme", "repos": ["api"], "branch": "main"})
    return profile.Project(slug="demo", name="Demo",
                           knowledge=profile.KnowledgeSources(connectors=[conn]))


async def test_sync_mirrors_and_indexes(home):
    seen: list[str] = []
    client = BitbucketClient("tok-1", transport=httpx.MockTransport(make_handler(seen)))
    ingestor = FakeIngestor()
    results = await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=ingestor)

    assert len(results) == 1
    r = results[0]
    assert (r.repo, r.sha, r.errors) == ("acme/api", HEAD, 0)
    assert r.files_written == 3 and r.files_indexed == 3 and r.chunks_added == 9
    mirror = home / "repos" / "acme" / "api"
    assert (mirror / "src/app.py").read_bytes() == FILES["src/app.py"]
    assert (mirror / "README.md").exists()
    assert not (mirror / "node_modules").exists()       # vendored dir skipped
    assert not (mirror / "assets/logo.png").exists()    # binary skipped
    assert not (mirror / "big.py").exists()             # >2MB skipped
    assert ingestor.calls[0].local_path == mirror
    assert ingestor.calls[0].local_sha == HEAD
    state = json.loads((home / "muse" / "bitbucket-state.json").read_text())
    assert state["acme/api"]["sha"] == HEAD
    assert seen and all(a == "Bearer tok-1" for a in seen)


async def test_unchanged_commit_skips_fetch_and_index(home):
    seen: list[str] = []
    client = BitbucketClient("tok-1", transport=httpx.MockTransport(make_handler(seen)))
    await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=FakeIngestor())
    ingestor = FakeIngestor()
    results = await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=ingestor)
    assert results[0].skipped_unchanged is True
    assert results[0].files_written == 0
    assert ingestor.calls == []


async def test_repository_pagination_and_basic_auth(home):
    seen: list[str] = []
    client = BitbucketClient("tok-2", email="qa@example.com",
                             transport=httpx.MockTransport(make_handler(seen)))
    assert await client.list_repositories("acme") == ["api", "web"]
    assert seen and all(a.startswith("Basic ") for a in seen)


async def test_config_from_legacy_clone_urls():
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket", settings={
        "username": "ajoshi",
        "repos": ["https://bitbucket.org/acme/api main", "https://bitbucket.org/acme/web.git main"]})
    cfg = config_from_connector(conn)
    assert cfg.workspace == "acme"
    assert cfg.repos == [("api", "main"), ("web", "main")]


async def test_config_per_repo_branch_wins_over_fallback():
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket", settings={
        "workspace": "acme", "branch": "main",
        "repos": ["https://bitbucket.org/acme/api.git develop", "web", "docs release"]})
    cfg = config_from_connector(conn)
    assert cfg.repos == [("api", "develop"), ("web", "main"), ("docs", "release")]


async def test_resolve_email_never_uses_bitbucket_username():
    jira = profile.ConnectorConfig("jira", "jira", "Jira",
                                   settings={"email": "qa@example.com"})
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket",
                                   settings={"workspace": "acme", "username": "ajoshi"})
    project = profile.Project(slug="demo", name="Demo",
                              knowledge=profile.KnowledgeSources(connectors=[jira, conn]))
    assert bitbucket_sync.resolve_email(project, conn) == "qa@example.com"

    bare = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket",
                                   settings={"workspace": "acme", "username": "ajoshi"})
    project2 = profile.Project(slug="demo", name="Demo",
                               knowledge=profile.KnowledgeSources(connectors=[bare]))
    assert bitbucket_sync.resolve_email(project2, bare) == ""


async def test_auth_falls_back_to_bearer_on_401(home):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        if request.headers.get("authorization", "").startswith("Basic "):
            return httpx.Response(401, json={"error": {"message": "bad credentials"}})
        return httpx.Response(200, json={"target": {"hash": HEAD}})

    client = BitbucketClient("tok-3", email="qa@example.com",
                             transport=httpx.MockTransport(handler))
    assert await client.branch_head("acme", "api", "main") == HEAD
    assert seen[0].startswith("Basic ") and seen[-1] == "Bearer tok-3"
    # The working form sticks for later requests.
    seen.clear()
    assert await client.branch_head("acme", "api", "main") == HEAD
    assert seen == ["Bearer tok-3"]


async def test_rate_limit_retries_then_succeeds(home):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}},
                                  headers={"retry-after": "0"})
        return httpx.Response(200, json={"target": {"hash": HEAD}})

    client = BitbucketClient("tok-4", transport=httpx.MockTransport(handler),
                             retry_delays=(0.0, 0.0, 0.0))
    assert await client.branch_head("acme", "api", "main") == HEAD
    assert attempts["n"] == 3


async def test_adopts_existing_clone_without_fetching_files(home, monkeypatch):
    seen: list[str] = []
    client = BitbucketClient("tok-5", transport=httpx.MockTransport(make_handler(seen)))
    monkeypatch.setattr(bitbucket_sync, "_adopt_clone", lambda repo, head, mirror: 3)
    ingestor = FakeIngestor(indexed=HEAD)
    results = await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=ingestor)
    assert results[0].skipped_unchanged is True
    assert results[0].files_written == 3
    assert ingestor.calls == []                      # index already current
    assert len(seen) == 1                            # only the branch-head call
    state = json.loads((home / "muse" / "bitbucket-state.json").read_text())
    assert state["acme/api"]["sha"] == HEAD


async def test_changed_commit_fetches_only_diffstat_files(home):
    seen: list[str] = []
    client = BitbucketClient("tok-6", transport=httpx.MockTransport(make_handler(seen)))
    await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=FakeIngestor())

    new_head = "def456abc123"
    fetched: list[str] = []

    def handler2(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/2.0/repositories/acme/api/refs/branches/main":
            return httpx.Response(200, json={"target": {"hash": new_head}})
        if path == f"/2.0/repositories/acme/api/diffstat/{HEAD}..{new_head}":
            return httpx.Response(200, json={"values": [
                {"status": "modified", "new": {"path": "src/app.py"}, "old": {"path": "src/app.py"}},
                {"status": "removed", "new": None, "old": {"path": "src/util.py"}},
            ]})
        prefix = f"/2.0/repositories/acme/api/src/{new_head}/"
        if path.startswith(prefix):
            fetched.append(path[len(prefix):])
            return httpx.Response(200, content=b"def main():\n    return 42\n")
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client2 = BitbucketClient("tok-6", transport=httpx.MockTransport(handler2))
    ingestor = FakeIngestor()
    results = await bitbucket_sync.sync_bitbucket(make_project(), client=client2, ingestor=ingestor)
    assert results[0].errors == 0 and results[0].sha == new_head
    assert fetched == ["src/app.py"]                 # unchanged files not refetched
    mirror = home / "repos" / "acme" / "api"
    assert (mirror / "src/app.py").read_bytes() == b"def main():\n    return 42\n"
    assert not (mirror / "src/util.py").exists()     # removed upstream
    assert ingestor.calls and ingestor.calls[0].local_sha == new_head
    assert ingestor.changed == ["src/app.py"]        # only changed files indexed
    assert ingestor.deleted == ["src/util.py"]


async def test_adopts_clone_then_applies_diffstat_when_branch_moved(home, monkeypatch):
    new_head = "def456abc123"
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/2.0/repositories/acme/api/refs/branches/main":
            return httpx.Response(200, json={"target": {"hash": new_head}})
        if path == f"/2.0/repositories/acme/api/diffstat/{HEAD}..{new_head}":
            return httpx.Response(200, json={"values": [
                {"status": "modified", "new": {"path": "src/app.py"}, "old": {"path": "src/app.py"}},
            ]})
        prefix = f"/2.0/repositories/acme/api/src/{new_head}/"
        if path.startswith(prefix):
            fetched.append(path[len(prefix):])
            return httpx.Response(200, content=b"def main():\n    return 7\n")
        return httpx.Response(404, json={"error": {"message": "not found"}})

    def fake_adopt(repo, sha, mirror):
        assert sha == HEAD                           # base is the indexed commit
        target = mirror / "src/app.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(FILES["src/app.py"])
        return 1

    monkeypatch.setattr(bitbucket_sync, "_adopt_clone", fake_adopt)
    client = BitbucketClient("tok-7", transport=httpx.MockTransport(handler))
    ingestor = FakeIngestor(indexed=HEAD)
    results = await bitbucket_sync.sync_bitbucket(make_project(), client=client, ingestor=ingestor)
    assert results[0].errors == 0 and results[0].sha == new_head
    assert fetched == ["src/app.py"]
    assert ingestor.changed == ["src/app.py"]
    state = json.loads((home / "muse" / "bitbucket-state.json").read_text())
    assert state["acme/api"]["sha"] == new_head


def test_missing_token_and_workspace_errors(home):
    with pytest.raises(BitbucketSyncError, match="no Bitbucket token"):
        BitbucketClient("")
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket", settings={})
    with pytest.raises(BitbucketSyncError, match="workspace"):
        config_from_connector(conn)
