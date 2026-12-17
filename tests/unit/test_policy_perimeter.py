"""Policy perimeter: default-deny reads, narrowed sign-in, redirect hops, sign-in origin (issue #9)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from oapw.core.config import reset_config
from oapw.project import Persona
from oapw.team import llm
from oapw.team.agents import common
from oapw.team.envs import load_env
from oapw.team.policy import Policy, PolicyViolation, fetch

QA_WEB = "https://app.qa.acme-portal.test"
QA_API = "https://api.qa.acme-portal.test"


@pytest.fixture(autouse=True)
def team_home(tmp_path, monkeypatch):
    import os

    from oapw.team import envs
    monkeypatch.setattr(envs, "_load_dotenv", lambda: None)
    for key in [k for k in os.environ if k.startswith("OAPW_URL_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "acme-portal.com")
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", QA_WEB)
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_API", QA_API)
    monkeypatch.setenv("OAPW_URL_STG_PORTAL_WEB", "https://app.stg.acme-portal.test")
    reset_config()
    llm.reset()
    yield tmp_path


def _qa() -> Policy:
    return Policy(env=load_env("qa"), agent="functional", may_write=True)


# ── Reads are default-deny ────────────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1:7130/api/projects",
    "http://192.168.1.5/admin",
    "http://10.0.0.9/internal",
    "https://metadata.google.internal/computeMetadata/v1/",
    "https://evil.example/collect?data=x",
    "https://app.dev.acme-portal.test/workers",          # another environment's host
])
def test_reads_outside_the_allowlist_are_refused(url):
    p = _qa()
    assert not p.enforce("GET", url).allowed, url
    assert p.blocked and url.split("?")[0] in p.blocked[-1]   # blocked reads are recorded


@pytest.mark.parametrize("url", [
    QA_WEB + "/workers",
    QA_API + "/api/workers",
    "https://fonts.googleapis.com/css2?family=Inter",
    "https://cdn.jsdelivr.net/npm/lib@1/dist.js",
    "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
])
def test_allowlisted_reads_pass(url):
    assert _qa().check("GET", url).allowed, url


def test_project_read_hosts_extend_the_allowlist():
    env = replace(load_env("qa"), read_hosts=("static.acme-assets.test",))
    p = Policy(env=env, agent="functional")
    assert p.check("GET", "https://static.acme-assets.test/app.js").allowed
    assert p.check("GET", "https://img.static.acme-assets.test/logo.png").allowed
    assert not p.check("GET", "https://other.acme-assets.test/app.js").allowed


def test_configured_local_env_host_is_readable_but_metadata_never_is():
    env = replace(load_env("qa"), services={"web": "http://127.0.0.1:3000"})
    p = Policy(env=env, agent="functional")
    assert p.check("GET", "http://127.0.0.1:3000/").allowed          # owner-configured dev service
    assert not p.check("GET", "http://127.0.0.1:7130/").allowed      # …but only that service's host:port is not implied
    assert not p.check("GET", "http://169.254.169.254/").allowed


# ── The login exemption is narrow ─────────────────────────────────────────────

def test_account_and_password_operations_are_not_sign_in():
    stg = Policy(env=load_env("stg"), agent="functional", may_write=True)
    for path in ("/account/delete", "/auth/password/change", "/api/users/register", "/token/mint",
                 "/auth/reset-password", "/api/account/destroy"):
        assert not stg.check("POST", "https://app.stg.acme-portal.test" + path).allowed, path
    assert stg.check("POST", "https://app.stg.acme-portal.test/api/auth/login").allowed
    assert stg.check("POST", "https://app.stg.acme-portal.test/api/token",
                     body="grant_type=password&username=u").allowed
    assert not stg.check("POST", "https://app.stg.acme-portal.test/oauth/token",
                         body="grant_type=client_credentials&client_id=x").allowed
    assert not stg.check("POST", "https://app.stg.acme-portal.test/oauth/token",
                         body='{"grant_type": "client_credentials"}').allowed


def test_broad_owner_login_regex_is_ignored_but_a_precise_one_is_honoured():
    broad = Policy(env=replace(load_env("stg"), login_paths=(".*",)), agent="functional", may_write=True)
    assert not broad.check("POST", "https://app.stg.acme-portal.test/api/workers").allowed
    precise = Policy(env=replace(load_env("stg"), login_paths=(r"^/api/custom-login$",)),
                     agent="functional", may_write=True)
    assert precise.check("POST", "https://app.stg.acme-portal.test/api/custom-login").allowed
    assert not precise.check("POST", "https://app.stg.acme-portal.test/api/custom-login/delete").allowed


def test_non_writer_still_only_gets_real_sign_in():
    reader = Policy(env=load_env("qa"), agent="smoke", may_write=False)
    assert reader.check("POST", QA_API + "/api/auth/login").allowed
    assert not reader.check("POST", QA_API + "/api/account/delete").allowed
    assert not reader.check("POST", QA_API + "/api/token", body="grant_type=client_credentials").allowed


# ── Redirect hops are re-checked ──────────────────────────────────────────────

def _transport(handler):
    return httpx.MockTransport(handler)


def test_fetch_refuses_redirect_escapes_and_allows_same_host():
    def handler(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if path == "/to-prod":
            return httpx.Response(302, headers={"location": "https://app.acme-portal.com/x"})
        if path == "/to-local":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:7130/x"})
        if path == "/to-evil":
            return httpx.Response(302, headers={"location": "https://evil.example/x"})
        if path == "/hop":
            return httpx.Response(302, headers={"location": "/ok"})
        return httpx.Response(200, text=f"ok from {host}")

    async def run():
        async with httpx.AsyncClient(transport=_transport(handler)) as client:
            p = _qa()
            for path in ("/to-prod", "/to-local", "/to-evil"):
                with pytest.raises(PolicyViolation):
                    await fetch(client, "GET", QA_WEB + path, policy=p)
            r = await fetch(client, "GET", QA_WEB + "/hop", policy=p)
            assert r.status_code == 200 and "ok from" in r.text
            assert len(p.blocked) == 3
    asyncio.run(run())


def test_generic_fetch_refuses_prod_and_private_redirects_and_strips_credentials():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers.get("authorization", "")
        if request.url.path == "/to-prod":
            return httpx.Response(302, headers={"location": "https://app.acme-portal.com/x"})
        if request.url.path == "/to-local":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:9999/x"})
        if request.url.path == "/away":
            return httpx.Response(302, headers={"location": "https://cdn.example.net/file"})
        return httpx.Response(200, text="ok")

    async def run():
        async with httpx.AsyncClient(transport=_transport(handler),
                                     headers={"Authorization": "Bearer secret-token"}) as client:
            for path in ("/to-prod", "/to-local"):
                with pytest.raises(PolicyViolation):
                    await fetch(client, "GET", "https://docs.example.org" + path)
            r = await fetch(client, "GET", "https://docs.example.org/away")
            assert r.status_code == 200
            assert seen["docs.example.org"] == "Bearer secret-token"
            assert seen["cdn.example.net"] == ""        # credentials never ride cross-host
    asyncio.run(run())


class _FakeResp:
    def __init__(self, status, headers=None, text=""):
        self.status = status
        self.headers = headers or {}
        self._text = text

    async def text(self):
        return self._text


def test_policy_request_rechecks_playwright_redirects():
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append((url, kwargs.get("headers", {}).get("authorization", "")))
        if url.endswith("/start"):
            return _FakeResp(302, {"location": "https://app.acme-portal.com/steal"})
        if url.endswith("/cdn"):
            return _FakeResp(302, {"location": "https://fonts.googleapis.com/css2"})
        return _FakeResp(200, {}, "done")

    ctx = SimpleNamespace(policy=_qa(), browser_context=SimpleNamespace(
        request=SimpleNamespace(fetch=fake_fetch)))
    with pytest.raises(PolicyViolation):
        asyncio.run(common.policy_request(ctx, "GET", QA_API + "/start", {"authorization": "Bearer t"}))
    status, body, final = asyncio.run(common.policy_request(ctx, "GET", QA_API + "/cdn", {"authorization": "Bearer t"}))
    assert status == 200 and final.startswith("https://fonts.googleapis.com")
    assert calls[-1][1] == ""                            # Authorization stripped on the cross-host hop


# ── Sign-in origin ────────────────────────────────────────────────────────────

PERSONA = Persona(name="qa-admin", env="qa", username="admin@acme.test", role="admin")


def test_sign_in_origin_accepts_env_and_pinned_hosts_only():
    env = replace(load_env("qa"), login_hosts=("acme.us.auth0.com",))
    common.assert_sign_in_origin(QA_WEB + "/login", env, PERSONA)
    common.assert_sign_in_origin("https://acme.us.auth0.com/u/login", env, PERSONA)
    common.assert_sign_in_origin("https://login.microsoftonline.com/t/oauth2/v2.0/authorize", env, PERSONA)
    with pytest.raises(common.LoginError, match="unexpected origin"):
        common.assert_sign_in_origin("https://evil.example/login", env, PERSONA)
    with pytest.raises(common.LoginError, match="unexpected origin"):
        common.assert_sign_in_origin("https://other.us.auth0.com/u/login", env, PERSONA)   # wrong tenant


class _FakePage:
    def __init__(self, lands_on: str):
        self.url = "about:blank"
        self.lands_on = lands_on
        self.fills = []

    async def goto(self, url, wait_until=None):
        self.url = self.lands_on

    async def wait_for_load_state(self, *a, **k):
        return None

    def locator(self, selector):
        raise AssertionError("credentials must not be typed on an unexpected origin")


def test_sign_in_aborts_without_typing_on_an_attacker_origin():
    env = replace(load_env("qa"), login_hosts=("acme.us.auth0.com",))
    page = _FakePage("https://evil.example/login")
    with pytest.raises(common.LoginError, match="unexpected origin"):
        asyncio.run(common.sign_in(page, env, PERSONA, "hunter2"))
    assert page.fills == []


def test_scaffold_fixture_and_setup_carry_the_perimeter():
    from oapw.team import automation
    files = automation.scaffold("/login")
    assert "page.context().route" in files["fixtures.ts"]
    assert "neverLogin" in files["fixtures.ts"] and "GetCredentialsForIdentity" not in files["fixtures.ts"]
    assert "assertOrigin" in files["auth.setup.ts"] and "E2E_LOGIN_HOSTS" in files["auth.setup.ts"]
