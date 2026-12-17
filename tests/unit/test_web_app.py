"""Web app: request guards, projects, setup, tasks, approvals, evidence files."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import approvals, llm
from oapw.web.app import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    import oapw.web.app as web_app
    monkeypatch.setattr(projects, "has_persona_secret", lambda slug, p: False)      # never the real keyring
    monkeypatch.setattr(web_app, "_credential_status", lambda p: {"atlassian": False, "bitbucket": False})
    reset_config()
    llm.reset()
    app = create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False, manage_system=False, auth=False)
    c = TestClient(app)
    c.headers["X-OAPW-Token"] = app.state.token
    yield c


def _project(client):
    assert client.post("/api/projects", json={"slug": "acme", "name": "Acme"}).status_code == 200
    body = {"name": "Acme", "web_service": "web", "api_service": "api", "production_hosts": ["acme.com"],
            "environments": {"qa": {"mode": "full", "services": {"web": "https://qa.acme.test", "api": "https://api.qa.acme.test"}},
                             "prod": {"mode": "full", "services": {"web": "https://acme.com"}}},
            "personas": [{"name": "qa-admin", "env": "qa", "role": "admin", "username": "a@acme.test"}],
            "knowledge": {"jira_jql": ["project = AC"], "repos": [{"url": "https://bitbucket.org/ws/r.git", "branch": "dev"}]}}
    r = client.put("/api/project", json=body)
    assert r.status_code == 200, r.text


def test_index_carries_token_and_mutations_need_it(client):
    page = client.get("/")
    assert client.app.state.token in page.text
    bare = TestClient(client.app)
    assert bare.post("/api/projects", json={"slug": "x", "name": "x"}).status_code == 403


def test_unknown_host_is_refused(client):
    assert client.get("/api/state", headers={"host": "evil.example"}).status_code == 403


def test_project_setup_roundtrip(client):
    _project(client)
    p = client.get("/api/project").json()
    assert p["environments"]["prod"]["is_production"] is True
    assert "knowledge" not in p                       # sources live on the Connections page now
    assert p["stories"]["jql"].startswith("assignee = currentUser()")
    assert "token" not in str(p["credentials"]).lower() or isinstance(p["credentials"]["atlassian"], bool)
    state = client.get("/api/state").json()
    assert state["project"]["slug"] == "acme" and state["envs"] == ["qa"]


def test_invalid_setup_is_rejected(client):
    _project(client)
    r = client.put("/api/project", json={"name": "Acme", "environments": {"qa": {"mode": "sometimes", "services": {}}}})
    assert r.status_code == 400 and "mode" in r.json()["detail"]


def test_tasks_refuse_production_and_create_for_test_envs(client):
    _project(client)
    assert client.post("/api/tasks", json={"title": "x", "env": "prod", "run": False}).status_code == 400
    r = client.post("/api/tasks", json={"title": "ABC-12", "env": "qa", "run": False})
    assert r.status_code == 200
    task = r.json()["task"]
    assert task["source"] == "jira"
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["items"][0]["agent"] == "orchestrator"
    assert client.get(f"/api/tasks/{task['id']}/junit.xml").status_code == 200


def test_cards_answer_through_the_page(client, monkeypatch):
    _project(client)
    monkeypatch.setattr(client.app.state.jobs, "start", lambda *a, **k: type("J", (), {"view": lambda self, with_log=True: {}})())
    qid = approvals.ask("question", "orchestrator", "Which role?", "body", ["Admin", "Worker"])
    cards = client.get("/api/cards").json()
    assert [c["id"] for c in cards] == [qid]
    r = client.post(f"/api/cards/{qid}/answer", json={"option": 2, "note": "workers only"})
    assert r.status_code == 200 and r.json()["answer"] == 2
    assert client.get("/api/cards").json() == []


def test_evidence_paths_cannot_escape(client):
    _project(client)
    assert client.get("/evidence/../../project.toml").status_code == 404
    assert client.get("/evidence/%2e%2e/%2e%2e/etc/passwd").status_code == 404


def test_project_switch_isolated(client):
    _project(client)
    assert client.post("/api/projects", json={"slug": "other", "name": "Other"}).status_code == 200
    assert client.get("/api/state").json()["project"]["slug"] == "other"
    assert client.post("/api/projects/acme/activate").status_code == 200
    assert client.get("/api/project").json()["slug"] == "acme"


def test_each_page_saves_only_its_own_sections(client):
    _project(client)
    r = client.put("/api/project", json={"roles": [{"name": "admin", "can_access": ["/admin"]}],
                                         "personas": [{"name": "qa-admin", "env": "qa", "role": "admin", "username": "a@acme.test"}]})
    assert r.status_code == 200, r.text
    p = client.get("/api/project").json()
    assert p["environments"]["qa"]["services"]["web"] == "https://qa.acme.test"     # untouched by the roles page
    assert p["roles"][0]["can_access"] == ["/admin"] and p["role_names"] == ["admin"]
    r = client.put("/api/project", json={"login": {"login_path": "/signin", "success_text": "Sign out"}})
    assert r.status_code == 200
    p = client.get("/api/project").json()
    assert p["roles"][0]["name"] == "admin" and p["login"]["login_path"] == "/signin"   # roles kept


def test_verify_without_password_and_discover_roles(client, monkeypatch):
    _project(client)
    monkeypatch.setattr(projects, "persona_secret", lambda slug, persona: "")
    r = client.post("/api/personas/verify", json={"name": "qa-admin"})
    assert r.status_code == 200 and r.json()["ok"] is False and "password" in r.json()["message"]
    assert client.post("/api/personas/verify", json={"name": "nobody"}).status_code == 404
    monkeypatch.setattr(client.app.state.jobs, "start", lambda *a, **k: type("J", (), {"view": lambda self, with_log=True: {}})())
    r = client.post("/api/roles/discover", json={"env": "qa"})
    assert r.status_code == 200
    detail = client.get(f"/api/tasks/{r.json()['task']['id']}").json()
    assert detail["items"][0]["agent"] == "orchestrator"
    assert client.post("/api/roles/discover", json={"env": "prod"}).status_code == 400


# ── System page: nothing from a terminal ──────────────────────────────────────

def test_system_page_works_without_a_project_and_saves_settings(client, monkeypatch):
    from oapw.web import system
    monkeypatch.setattr(system.OllamaManager, "is_up", lambda self, timeout=2.0: False)
    s = client.get("/api/system").json()
    assert s["ollama"]["up"] is False and s["settings"]["ollama_autostart"] is True
    assert {m["name"] for m in s["models"]} >= {"qwen2.5:3b", "nomic-embed-text"}
    saved = client.post("/api/system/settings", json={"ollama_autostart": False, "anything_else": 1}).json()
    assert saved["ollama_autostart"] is False and "anything_else" not in saved
    assert client.post("/api/system/settings", json={"trace": "sometimes"}).status_code == 400
    assert client.post("/api/system/settings", json={"video": "always"}).json()["video"] == "always"
    assert client.get("/api/system").json()["settings"]["ollama_autostart"] is False


def test_only_the_apps_own_models_can_be_downloaded(client, monkeypatch):
    from oapw.web import system
    monkeypatch.setattr(system.OllamaManager, "is_up", lambda self, timeout=2.0: True)
    assert client.post("/api/system/models/pull", json={"name": "some/other-model"}).status_code == 400


def test_ollama_start_without_ollama_installed_says_how_to_get_it(monkeypatch):
    from oapw.web import system
    mgr = system.OllamaManager()
    monkeypatch.setattr(system.OllamaManager, "is_up", lambda self, timeout=2.0: False)
    monkeypatch.setattr(system.OllamaManager, "binary", staticmethod(lambda: ""))
    r = mgr.start()
    assert r["ok"] is False and "ollama.com" in r["message"]
    assert mgr.stop()["ok"] is False          # never stops an Ollama it did not start


def test_login_item_is_written_and_removed(tmp_path, monkeypatch):
    import plistlib

    from oapw.web import system
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(system, "is_macos", lambda: True)
    monkeypatch.setattr(system.subprocess, "run", lambda *a, **k: None)
    assert system.set_login_item(True, 7130, tmp_path)["ok"]
    plist = plistlib.loads(system.launch_agent_path().read_bytes())
    assert plist["ProgramArguments"][-4:] == ["serve", "--no-open", "--port", "7130"]
    assert plist["WorkingDirectory"] == str(tmp_path) and plist["RunAtLoad"] is True
    assert system.login_item_enabled()
    assert system.set_login_item(False, 7130, tmp_path)["ok"] and not system.login_item_enabled()


def test_applescript_quoting_survives_spaces_and_quotes():
    from oapw.web import system
    q = system._quote("/Users/me/My Project's \"files\"")
    assert q.startswith("'") and '\\"files\\"' in q and "'\\\\''" in q


# ── Advanced features ─────────────────────────────────────────────────────────

def test_test_data_recipes_saved_from_the_page(client):
    _project(client)
    recipe = {"name": "cust", "description": "a customer", "envs": ["qa"], "auto": True,
              "setup": [{"method": "POST", "path": "/api/customers", "body": '{"name": "{{run}}"}', "save": {"customer_id": "id"}}],
              "teardown": [{"method": "DELETE", "path": "/api/customers/{{customer_id}}"}]}
    assert client.put("/api/testdata", json={"recipes": [recipe]}).json()["recipes"] == 1
    got = client.get("/api/testdata").json()
    assert got["recipes"][0]["setup"][0]["save"] == {"customer_id": "id"} and got["envs"] == ["qa"]
    assert client.put("/api/testdata", json={"recipes": [recipe, recipe]}).status_code == 400
    assert client.post("/api/testdata/try", json={"recipe": "nope", "env": "qa"}).status_code == 400


def test_digest_settings_keep_secrets_out_of_the_project(client, monkeypatch):
    _project(client)
    stored = {}
    monkeypatch.setattr(projects, "set_notify_secret", lambda slug, k, v: stored.__setitem__(k, v))
    monkeypatch.setattr(projects, "notify_secret", lambda slug, k: stored.get(k, ""))
    r = client.put("/api/notify", json={"daily_at": "08:30", "teams": True, "secrets": {"teams_webhook": "https://hook.example/x"}})
    assert r.status_code == 200
    n = client.get("/api/notify").json()
    assert n["daily_at"] == "08:30" and n["secrets"]["teams_webhook"] is True and "hook.example" not in str(n)
    assert "hook.example" not in (projects.home() / "projects" / "acme" / "project.toml").read_text()
    assert client.put("/api/notify", json={"daily_at": "8.30"}).status_code == 400
    assert "QA Agent Team" in client.get("/api/notify/preview").json()["text"]


def test_override_lessons_compare_and_release_guards(client):
    _project(client)
    assert client.get("/api/lessons").json() == []
    assert client.post("/api/item/W999/override", json={"criterion": "x", "verdict": "passed", "note": "y"}).status_code == 404
    assert client.post("/api/compare", json={"a": "qa", "b": "qa"}).status_code == 400
    assert client.post("/api/compare", json={"a": "qa", "b": "prod"}).status_code == 400      # production refused
    assert client.get("/api/release?version=&env=qa").status_code == 400
    assert client.post("/api/record", json={"env": "prod"}).status_code == 400
    assert client.get("/api/deploys").json() == {"history": [], "watched": []}


def test_project_bundle_export_and_import_guard(client, monkeypatch):
    _project(client)
    from oapw.project import bundle
    monkeypatch.setattr(bundle, "_docs", lambda where: [])
    r = client.get("/api/project/export")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert bundle.read_manifest(r.content)["slug"] == "acme"
    dup = client.post("/api/projects/import-bundle", content=r.content, headers={"Content-Type": "application/zip"})
    assert dup.status_code == 409
    assert client.post("/api/projects/import-bundle", content=b"junk").status_code == 400


def test_setup_keeps_deploy_watcher_and_openapi_settings(client):
    _project(client)
    env = client.get("/api/project").json()["environments"]["qa"]
    env.update(deploy_watch=True, version_url="https://api.qa.acme.test/version", openapi_url="https://api.qa.acme.test/openapi.json")
    env.pop("is_production")
    assert client.put("/api/project", json={"environments": {"qa": env}}).status_code == 200
    again = client.get("/api/project").json()
    qa = again["environments"]["qa"]
    assert qa["deploy_watch"] is True and qa["openapi_url"].endswith("openapi.json") and qa["deploy_types"] == ["smoke", "regression"]
    assert again["source_weights"]["jira"] == 1.0 and again["source_weights"]["confluence"] < 1.0
    assert client.put("/api/project", json={"source_weights": {"jira": 0.9, "confluence": 1.0}}).status_code == 200
    assert client.get("/api/project").json()["source_weights"]["confluence"] == 1.0


def test_integrations_page_saves_settings_and_keeps_secrets_out(client, monkeypatch):
    _project(client)
    monkeypatch.setattr(client.app.state.helpers, "start_dispatch", lambda **k: {})      # nothing runs in the background
    stored = {}
    monkeypatch.setattr(projects, "set_scoped_secret", lambda slug, scope, value, key="token": stored.__setitem__(scope, value))
    monkeypatch.setattr(projects, "scoped_secret", lambda slug, scope, key="token": stored.get(scope, ""))
    body = {"automation": {"provider": "gitlab", "repo_url": "https://gitlab.com/acme/e2e.git", "folder": "e2e"},
            "mailbox": {"type": "mailpit", "url": "http://mailpit.local:8025"},
            "test_management": {"type": "xray", "project_key": "AC", "client_id": "cid"},
            "locales": ["fr-FR", " "], "stories": {"review_statuses": ["Ready for Development"], "retest_bugs": True},
            "envs": {"qa": {"allow_load": True, "logs": {"type": "seq", "url": "https://seq.qa.acme.test"}}, "prod": {"allow_load": True}},
            "secrets": {"automation": "glpat-secret", "logs-qa": "seq-key"}}
    d = client.put("/api/integrations", json=body).json()
    assert d["automation"]["provider"] == "gitlab" and d["automation"]["has_token"] is True and "glpat" not in str(d)
    assert d["envs"]["qa"]["allow_load"] and d["envs"]["qa"]["has_key"] and "prod" not in d["envs"]
    assert d["locales"] == ["fr-FR"] and d["stories"]["retest_bugs"] is True
    toml = (projects.home() / "projects" / "acme" / "project.toml").read_text()
    assert "glpat-secret" not in toml and "seq-key" not in toml
    assert client.put("/api/integrations", json={"automation": {"provider": "svn"}}).status_code == 400
    assert client.post("/api/automation", json={"suite_ids": []}).status_code == 400
    r = client.post("/api/stories/review", json={"keys": ["abc-12"], "env": "qa"}).json()
    assert len(r["tasks"]) == 1
    assert client.post("/api/bugs/retest", json={"keys": [], "env": "qa"}).status_code == 400
    assert client.post("/api/integrations/test", json={"what": "nothing"}).json()["ok"] is False
