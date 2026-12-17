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
    def __init__(self):
        self.calls = []

    async def sync_repo(self, repo):
        self.calls.append(repo)
        return SyncResult(repo_name=repo.name, files_indexed=3, chunks_added=9, sha=repo.local_sha)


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
    assert cfg.repos == ["api", "web"]


def test_missing_token_and_workspace_errors(home):
    with pytest.raises(BitbucketSyncError, match="no Bitbucket token"):
        BitbucketClient("")
    conn = profile.ConnectorConfig("bitbucket", "bitbucket", "Bitbucket", settings={})
    with pytest.raises(BitbucketSyncError, match="workspace"):
        config_from_connector(conn)
