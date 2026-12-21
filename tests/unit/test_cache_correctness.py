"""Issue #15 — cache correctness: auth-scoped API cache, mutation
invalidation, TTL propagation L2→L1, project namespacing, L1 thread safety."""

from __future__ import annotations

import threading
import time

import pytest
from oapw.cache.l1_memory import L1Cache
from oapw.cache.manager import CacheManager
from oapw.core.config import reset_config


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    reset_config()
    yield tmp_path
    reset_config()


def test_l1_warm_respects_remaining_ttl(tmp_path):
    cm = CacheManager(data_dir=tmp_path)
    cm.set("api", "k", {"v": 1}, ttl=1)
    # Simulate a cold L1 (new process): read through a fresh manager on the
    # same L2 — the warmed entry must still die with the original TTL.
    cm2 = CacheManager(data_dir=tmp_path)
    assert cm2.get("api", "k") == {"v": 1}
    time.sleep(1.2)
    assert cm2.get("api", "k") is None


def test_namespacing_isolates_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_PROJECT_NAME", "alpha")
    reset_config()
    a = CacheManager(data_dir=tmp_path)
    a.set_locator("intent|sig", "locator-a")
    monkeypatch.setenv("OAPW_PROJECT_NAME", "beta")
    reset_config()
    b = CacheManager(data_dir=tmp_path)
    assert b.get_locator("intent|sig") is None
    b.set_locator("intent|sig", "locator-b")
    assert b.get_locator("intent|sig") == "locator-b"
    monkeypatch.setenv("OAPW_PROJECT_NAME", "alpha")
    reset_config()
    a2 = CacheManager(data_dir=tmp_path)
    assert a2.get_locator("intent|sig") == "locator-a"


def test_l1_concurrent_stress_is_clean():
    cache = L1Cache(max_size=256)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(500):
                cache.set(f"k{n}-{i % 50}", i, ttl=60)
                cache.get(f"k{n}-{i % 50}")
                if i % 97 == 0:
                    cache.delete_prefix(f"k{n}-1")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# ── Hybrid API client ────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status: int, body, url: str = ""):
        self.status = status
        self._body = body
        self.url = url

    @property
    def ok(self):
        return 200 <= self.status < 300

    async def json(self):
        return self._body

    async def text(self):
        return str(self._body)


class _Ctx:
    """Fake Playwright APIRequestContext: /api/me depends on the auth header."""

    def __init__(self):
        self.calls = 0
        self.state = {"name": "initial"}

    async def get(self, url, params=None, headers=None):
        self.calls += 1
        auth = (headers or {}).get("Authorization", "")
        if url.endswith("/api/me"):
            if auth == "Bearer admin-token":
                return _Resp(200, {"user": "admin"}, url)
            return _Resp(401, {"error": "unauthenticated"}, url)
        return _Resp(200, dict(self.state), url)

    async def post(self, url, data=None, form=None, headers=None):
        self.calls += 1
        self.state = {"name": "updated"}
        return _Resp(201, dict(self.state))

    async def put(self, url, data=None, headers=None):
        return await self.post(url, data=data, headers=headers)

    async def patch(self, url, data=None, headers=None):
        return await self.post(url, data=data, headers=headers)

    async def delete(self, url, headers=None):
        return _Resp(204, {})


async def test_api_cache_is_auth_scoped_and_mutation_invalidates(tmp_path):
    from oapw.hybrid.api_client import ApiClient
    ctx = _Ctx()
    client = ApiClient(ctx, base_url="https://app.qa.test", cache=CacheManager(data_dir=tmp_path))

    client.set_bearer_token("admin-token")
    me = await client.get_json("/api/me")
    assert me == {"user": "admin"}
    calls_after_admin = ctx.calls
    # Cached for the same auth scope:
    assert await client.get_json("/api/me") == {"user": "admin"}
    assert ctx.calls == calls_after_admin

    # Anonymous must NOT be served the admin body:
    client.clear_auth()
    with pytest.raises(AssertionError):
        await client.get_json("/api/me")
    assert ctx.calls > calls_after_admin

    # Mutation invalidates the cached resource:
    first = await client.get_json("/api/state")
    assert first == {"name": "initial"}
    await client.post_json("/api/state", json={"name": "updated"})
    assert await client.get_json("/api/state") == {"name": "updated"}


async def test_off_host_absolute_url_is_refused(tmp_path):
    from oapw.hybrid.api_client import ApiClient
    client = ApiClient(_Ctx(), base_url="https://app.qa.test", cache=CacheManager(data_dir=tmp_path))
    client.set_bearer_token("admin-token")
    with pytest.raises(ValueError, match="off-host"):
        await client.get("https://attacker.example/api/me")
