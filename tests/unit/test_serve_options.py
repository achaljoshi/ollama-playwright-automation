"""qa-team serve hosting options: --host/--extra-host, env fallbacks, Host guard."""

from __future__ import annotations

from fastapi.testclient import TestClient
from oapw.cli.project_cmd import resolve_serve_options
from oapw.web.app import create_app


def test_defaults_keep_localhost_only():
    assert resolve_serve_options(None, None, {}) == ("127.0.0.1", ())
    assert resolve_serve_options("", [], {}) == ("127.0.0.1", ())


def test_cli_options_win_over_env():
    env = {"OAPW_WEB_HOST": "0.0.0.0", "OAPW_WEB_EXTRA_HOSTS": "env.example.com"}
    assert resolve_serve_options("127.0.0.1", ["cli.example.com"], env) == \
        ("127.0.0.1", ("cli.example.com",))


def test_env_fallbacks():
    env = {"OAPW_WEB_HOST": "0.0.0.0",
           "OAPW_WEB_EXTRA_HOSTS": "qa-tunnel.example.com, qa.example.com:8443 ,"}
    assert resolve_serve_options(None, None, env) == \
        ("0.0.0.0", ("qa-tunnel.example.com", "qa.example.com:8443"))


def test_extra_hosts_deduplicated():
    assert resolve_serve_options(None, ["a.example.com", "a.example.com"], {})[1] == ("a.example.com",)


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    app = create_app(port=7130, extra_hosts=("qa-tunnel.example.com",),
                     start_scheduler=False, manage_system=False, auth=False)
    return TestClient(app, raise_server_exceptions=False)


def test_host_guard_accepts_extra_host(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.get("/", headers={"host": "qa-tunnel.example.com"}).status_code == 200
    assert client.get("/", headers={"host": "127.0.0.1:7130"}).status_code == 200


def test_host_guard_still_rejects_unknown_hosts(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    resp = client.get("/", headers={"host": "evil.example.com"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "unknown host"
