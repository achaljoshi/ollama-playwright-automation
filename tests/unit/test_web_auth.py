"""Web login: setup flow, sessions, rate limiting, guard ordering, enablement."""

from __future__ import annotations

import os
import stat

import pytest
from fastapi.testclient import TestClient
from oapw.web import auth as web_auth
from oapw.web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "file")
    monkeypatch.delenv("OAPW_WEB_AUTH", raising=False)
    monkeypatch.setattr(web_auth, "PBKDF2_ITERATIONS", 1000)  # speed; format test checks the real default
    return tmp_path / "home"


def _client(**kw) -> TestClient:
    app = create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False,
                     manage_system=False, **kw)
    return TestClient(app, raise_server_exceptions=False)


def _setup_code(home) -> str:
    return (home / "muse" / "setup-code.txt").read_text().strip()


def _complete_setup(client, home):
    r = client.post("/setup", json={"code": _setup_code(home), "password": PASSWORD},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    assert web_auth.SESSION_COOKIE in r.cookies
    return r


# ── Hashing ─────────────────────────────────────────────────────────────────

def test_password_hash_format_and_verify():
    assert web_auth.PBKDF2_ITERATIONS >= 600_000
    stored = web_auth.hash_password("s3cret-password", iterations=1000)
    scheme, iters, salt, digest = stored.split("$")
    assert scheme == "pbkdf2" and int(iters) == 1000 and salt and digest
    assert web_auth.verify_password("s3cret-password", stored)
    assert not web_auth.verify_password("wrong", stored)
    assert not web_auth.verify_password("s3cret-password", "garbage")
    assert web_auth.hash_password("x", iterations=1000) != web_auth.hash_password("x", iterations=1000)


# ── Setup mode ──────────────────────────────────────────────────────────────

def test_setup_mode_gates_everything_but_setup(home):
    client = _client(auth=True)
    assert client.get("/", follow_redirects=False).status_code == 302
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
    assert client.get("/login", follow_redirects=False).headers["location"] == "/setup"
    assert client.get("/api/state").status_code == 401
    assert client.get("/setup").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    code_file = home / "muse" / "setup-code.txt"
    assert code_file.is_file()
    assert stat.S_IMODE(os.stat(code_file).st_mode) == 0o600


def test_setup_flow_end_to_end(home):
    client = _client(auth=True)
    _complete_setup(client, home)
    # Session from setup works; index carries the CSRF token only now.
    page = client.get("/")
    assert page.status_code == 200 and client.app.state.token in page.text
    # Setup code is single-use and gone.
    assert not (home / "muse" / "setup-code.txt").exists()
    assert client.post("/setup", json={"code": "x", "password": PASSWORD}).status_code == 409
    # Mutations still need the CSRF token after auth.
    client.headers.pop("X-OAPW-Token", None)
    assert client.post("/api/projects", json={"slug": "x", "name": "x"}).status_code == 403


def test_setup_rejects_short_password(home):
    client = _client(auth=True)
    r = client.post("/setup", json={"code": _setup_code(home), "password": "short"})
    assert r.status_code == 400 and "10" in r.json()["detail"]
    assert not web_auth.has_password()


def test_wrong_setup_code_regenerates_after_five(home):
    client = _client(auth=True)
    first = _setup_code(home)
    for _ in range(4):
        assert client.post("/setup", json={"code": "nope", "password": PASSWORD}).status_code == 403
    r = client.post("/setup", json={"code": "nope", "password": PASSWORD})
    assert r.status_code == 403 and "new code" in r.json()["detail"]
    assert _setup_code(home) != first
    # The old code no longer works; the new one does.
    assert client.post("/setup", json={"code": first, "password": PASSWORD}).status_code == 403
    _complete_setup(client, home)


# ── Login / logout ──────────────────────────────────────────────────────────

def test_login_logout_cycle(home):
    client = _client(auth=True)
    _complete_setup(client, home)
    token = client.app.state.token
    assert client.post("/logout", headers={"X-OAPW-Token": token},
                       follow_redirects=False).status_code == 303
    # Session invalidated: pages redirect, APIs 401.
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/state").status_code == 401
    assert client.post("/login", json={"password": "wrong"}).status_code == 401
    r = client.post("/login", json={"password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and web_auth.SESSION_COOKIE in r.cookies
    assert client.get("/").status_code == 200


def test_login_rate_limit_lockout(home):
    client = _client(auth=True)
    _complete_setup(client, home)
    client.post("/logout", headers={"X-OAPW-Token": client.app.state.token})
    for _ in range(5):
        assert client.post("/login", json={"password": "wrong"}).status_code == 401
    # Locked out: even the right password is refused for now.
    assert client.post("/login", json={"password": PASSWORD}).status_code == 429


def test_session_cookie_flags(home):
    client = _client(auth=True)
    r = _complete_setup(client, home)
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert "Secure" not in cookie  # plain http in tests
    client.post("/logout", headers={"X-OAPW-Token": client.app.state.token})
    r = client.post("/login", json={"password": PASSWORD}, follow_redirects=False,
                    headers={"x-forwarded-proto": "https"})
    assert "Secure" in r.headers["set-cookie"]


# ── Guard ordering + enablement ─────────────────────────────────────────────

def test_host_guard_runs_before_auth(home):
    client = _client(auth=True)
    assert client.get("/login", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403


def test_auth_disabled_preserves_current_behaviour(home):
    client = _client(auth=False)
    assert client.get("/").status_code == 200
    assert client.app.state.token in client.get("/").text


def test_auth_resolution(home, monkeypatch):
    assert web_auth.resolve_auth_enabled(("tunnel.example",), None) is True   # hosted
    assert web_auth.resolve_auth_enabled((), None) is False                  # localhost, no password
    web_auth.set_password(PASSWORD)
    assert web_auth.resolve_auth_enabled((), None) is True                   # password exists
    monkeypatch.setenv("OAPW_WEB_AUTH", "0")
    assert web_auth.resolve_auth_enabled(("tunnel.example",), None) is False
    monkeypatch.setenv("OAPW_WEB_AUTH", "1")
    assert web_auth.resolve_auth_enabled((), False) is True                   # env wins over arg


def test_reset_password_cli(home):
    from oapw.cli.main import app as cli_app
    from typer.testing import CliRunner

    client = _client(auth=True)
    _complete_setup(client, home)
    assert web_auth.has_password()
    result = CliRunner().invoke(cli_app, ["web", "reset-password"])
    assert result.exit_code == 0, result.output
    assert not web_auth.has_password()
    code = _setup_code(home)
    assert code and code not in result.output  # code is never printed
