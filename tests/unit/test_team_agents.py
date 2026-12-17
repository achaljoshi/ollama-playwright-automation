"""Projects and the Phase 2 agents, against a small fake web app in a real Chromium. The model is faked."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from oapw import project as projects
from oapw.agents.models import Plan, RunResult, RunStatus
from oapw.core.config import reset_config
from oapw.team import agents as registry
from oapw.team import approvals, board, dispatcher, llm, report, service
from oapw.team.agents import common
from oapw.team.agents.models import (
    CriterionJudgment,
    Readiness,
    ReviewJudgment,
    TestDesign,
)
from oapw.team.envs import EnvError, is_prod_host, load_env

# ── A tiny application under test ─────────────────────────────────────────────

LOGIN_PAGE = b"""<html><body><h1>Acme Portal</h1>
<form method="post" action="/login"><input type="email" name="email"><input type="password" name="password">
<button type="submit">Sign in</button></form></body></html>"""
HOME_PAGE = b"""<html><body><nav><a href="/">Home</a><a href="/reports">Reports</a><a href="/admin">Admin</a></nav>
<h1>Welcome, Admin</h1><p>3 workers</p></body></html>"""
WORKER_HOME = b"""<html><body><nav><a href="/">Home</a><a href="/reports">Reports</a></nav><h1>Welcome, Worker</h1></body></html>"""
APP_FLAGS = {"worker_can_open_admin": False}   # flip to plant an access-control bug


class _App(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _session(self) -> str:
        cookie = self.headers.get("Cookie") or ""
        return "worker" if "session=worker" in cookie else ("admin" if "session=ok" in cookie else "")

    def _signed_in(self) -> bool:
        return bool(self._session())

    def _send(self, code, body=b"", ctype="text/html", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/missing":
            return self._send(404, b"<html><body>Not found</body></html>")
        if self.path == "/health":
            return self._send(200, b'{"status":"ok"}', "application/json")
        if self.path == "/api/workers":
            if not self._signed_in():
                return self._send(401, b'{"error":"unauthorized"}', "application/json")
            return self._send(200, json.dumps([{"id": 1, "name": "Ann"}]).encode(), "application/json")
        role = self._session()
        if self.path == "/admin":
            if role == "admin" or (role == "worker" and APP_FLAGS["worker_can_open_admin"]):
                return self._send(200, b"<html><body><nav><a href='/'>Home</a></nav><h1>Admin settings</h1></body></html>")
            return self._send(302, headers={"Location": "/"})
        if self.path == "/reports" and role:
            return self._send(200, b"<html><body><nav><a href='/'>Home</a></nav><h1>Reports</h1></body></html>")
        if not role:
            return self._send(200, LOGIN_PAGE)
        return self._send(200, WORKER_HOME if role == "worker" else HOME_PAGE)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        form = self.rfile.read(length).decode()
        if self.path == "/login" and "password=pw" in form:
            session = "worker" if "worker" in form else "ok"
            return self._send(303, headers={"Location": "/", "Set-Cookie": f"session={session}; Path=/"})
        if self.path == "/login":
            return self._send(200, LOGIN_PAGE)
        return self._send(201, b'{"id": 2}', "application/json")


@pytest.fixture(scope="module")
def app_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _App)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    for var in ("OAPW_PROJECT_FILE", "OAPW_PRODUCTION_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(common, "persona_secret", lambda slug, persona: "pw")   # never the real keyring
    monkeypatch.setattr(dispatcher, "_rag", lambda: None)                       # no Ollama embeddings
    reset_config()
    llm.reset()
    yield tmp_path


@pytest.fixture
def acme(app_url):
    p = projects.create("acme", "Acme Portal")
    p.web_service, p.api_service = "web", "api"
    p.production_hosts = ["acme.com"]
    p.environments = {
        "qa": projects.Environment("qa", "full", {"web": app_url, "api": app_url}),
        "stg": projects.Environment("stg", "read_mostly", {"web": app_url, "api": app_url}),
        "prod": projects.Environment("prod", "full", {"web": "https://portal.acme.com"}),
    }
    p.personas = [projects.Persona("qa-admin", "qa", "admin@acme.test", role="admin"),
                  projects.Persona("stg-admin", "stg", "admin@acme.test", role="admin")]
    projects.save(p)
    projects.activate("acme")
    return p


def fake_llm(monkeypatch, design: TestDesign | None = None, review=None, judge=None):
    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is Readiness:
            return Readiness(ready=True, focus="workers list", test_types=["api", "functional"])
        if schema is TestDesign:
            return design or TestDesign(cases=[])
        if schema is ReviewJudgment:
            return review(prompt) if review else ReviewJudgment(verdict="passed", confidence=0.9)
        if schema is CriterionJudgment:
            return judge(prompt) if judge else CriterionJudgment(verdict="passed", confidence=0.9, explanation="ok")
        raise AssertionError(schema)

    monkeypatch.setattr(llm.TeamLLM, "structured", structured)


# ── Projects ──────────────────────────────────────────────────────────────────

def test_project_roundtrip_and_environment_rules(acme):
    again = projects.get("acme")
    assert again.environments["qa"].services["web"] == acme.environments["qa"].services["web"]
    assert again.environments["prod"].is_production           # named prod: production whatever the mode
    assert [e.name for e in again.test_environments] == ["qa", "stg"]
    assert load_env("qa").project == "acme"
    with pytest.raises(EnvError, match="is production"):
        load_env("prod")
    assert is_prod_host("portal.acme.com") and is_prod_host("api.acme.com")   # env hosts + suffix


def test_projects_are_isolated_by_data_dir(acme, tmp_path):
    from oapw.core.config import get_config
    assert get_config().data_dir == acme.data_path
    projects.create("other", "Other App")
    projects.activate("other")
    assert get_config().data_dir == projects.get("other").data_path
    assert projects.current().slug == "other"


def test_import_from_dotenv(tmp_path):
    env_file = tmp_path / "sample.env"
    env_file.write_text(
        "OAPW_URL_QA_PORTAL_WEB=https://app.qa.example.net\n"
        "OAPW_URL_QA_PORTAL_API=https://api.qa.example.net\n"
        "OAPW_URL_STG_PORTAL_WEB=https://app.stg.example.net\n"
        "OAPW_URL_PROD_PORTAL_WEB=https://app.example.com\n"
        "BITBUCKET_REPO_1=git@ssh.bitbucket.org:ws/api.git\nBITBUCKET_BRANCH=qa\n"
    )
    p = projects.import_from_dotenv("ex", "Example", env_file, production_hosts=["example.com"])
    assert p.web_service == "portal_web" and p.environments["prod"].mode == "denied"
    assert p.environments["stg"].mode == "read_mostly"
    assert p.knowledge.repos[0].branch == "qa"


def test_project_validation():
    p = projects.Project(slug="Bad Slug", name="x")
    with pytest.raises(projects.ProjectError):
        p.validate()
    p = projects.Project(slug="ok", name="x", environments={"qa": projects.Environment("qa", services={"web": "ftp://x"})})
    with pytest.raises(projects.ProjectError, match="http"):
        p.validate()


# ── Agents end to end (real browser, fake model) ──────────────────────────────

async def test_full_pipeline_api_case(acme, monkeypatch):
    design = TestDesign(summary="workers", cases=[
        {"id": "TC1", "title": "Admin lists workers", "type": "api", "role": "admin",
         "criteria": [], "api": {"method": "GET", "path": "/api/workers", "expected_status": 200,
                                 "expect_fields": ["id", "name"]}},
    ])
    fake_llm(monkeypatch, design=design)
    task = service.create_task("List workers", "qa")
    await dispatcher.dispatch_once()

    items = {i.agent_type: i for i in board.list_items(task.id) if i.agent_type != "reviewer"}
    assert items["orchestrator"].stage == "done"
    assert items["smoke"].verdict == "passed", items["smoke"].reason
    api = items["api"]
    assert api.stage == "done" and api.verdict == "passed", api.reason
    assert "reviewed by" in api.reason
    states = [(i.id, i.agent_type, i.stage, i.verdict, i.reason[:160]) for i in board.list_items(task.id)]
    assert board.get_task(task.id).status == "done", states
    assert board.get_task(task.id).plan["types"] == ["api", "functional"]

    summary = report.task_summary(task.id)
    crit = next(i for i in summary["items"] if i["id"] == api.id)["criteria"]
    assert {c["criterion"] for c in crit} >= {"response has 'id'", "response has 'name'"}
    assert all(c["evidence"] and c["evidence"][0]["url"].startswith("/evidence/") for c in crit)
    assert "<testcase" in report.junit(task.id) and "passed" in report.html_report(task.id)

    # The run's test record: saved next to the evidence by the dispatcher, case by case.
    from oapw.team.store import evidence_root
    saved = evidence_root() / task.id
    rec = json.loads((saved / "test-record.json").read_text())
    api_case = next(c for c in rec["cases"] if c["type"] == "api")
    assert api_case["result"] == "passed" and api_case["runs"][0]["item"] == api.id
    assert api_case["runs"][0]["checks"] and all(ch["evidence"] for ch in api_case["runs"][0]["checks"])
    md = (saved / "test-record.md").read_text()
    assert f"Tested by {api.id} (api): **passed**" in md and "Test cases designed for this story" in report.html_report(task.id)

    # The Curator ran after the tests and offers the passing case for the regression suite.
    assert any(i.agent_type == "curator" and i.stage == "done" for i in board.list_items(task.id))
    promote = [c for c in approvals.list_cards(kind="promote_script") if c.task_id == task.id]
    assert promote and promote[0].payload["items"] == [api.id]


async def test_api_signs_in_after_401_without_a_role(acme, monkeypatch):
    design = TestDesign(cases=[{"title": "Workers need a session", "type": "api",
                                "api": {"path": "/api/workers", "expected_status": [200]}}])
    fake_llm(monkeypatch, design=design)
    task = service.create_task("workers", "qa", ["api"])
    await dispatcher.dispatch_once()
    api = next(i for i in board.list_items(task.id) if i.agent_type == "api")
    assert api.verdict == "passed" and api.result["data"]["persona"] == "qa-admin"


async def test_read_mostly_env_does_not_send_writes(acme, monkeypatch):
    design = TestDesign(cases=[{"title": "Create worker", "type": "api", "role": "admin",
                                "api": {"method": "POST", "path": "/api/workers", "expected_status": [201]}}])
    fake_llm(monkeypatch, design=design)
    task = service.create_task("create worker", "stg", ["api"])
    await dispatcher.dispatch_once()
    api = next(i for i in board.list_items(task.id) if i.agent_type == "api")
    assert api.verdict == "unverified" and "not sent" in api.result["summary"]


async def test_smoke_failure_holds_the_task(acme, monkeypatch):
    p = projects.get("acme")
    p.environments["qa"].services["api"] = "http://127.0.0.1:9"   # nothing listens there
    projects.save(p)
    projects.activate("acme")
    fake_llm(monkeypatch, design=TestDesign(cases=[{"title": "x", "type": "api", "api": {"path": "/health"}}]))
    task = service.create_task("anything", "qa")
    await dispatcher.dispatch_once()
    items = {i.agent_type: i for i in board.list_items(task.id)}
    assert items["smoke"].verdict == "failed"
    assert items["api"].stage == "blocked" and "environment issue" in items["api"].reason


async def test_functional_case_judged_from_the_page(acme, monkeypatch):
    async def fake_run(self, goal, page):
        await page.goto(page.url)          # already signed in by the agent; nothing else to do
        return RunResult(goal=goal, status=RunStatus.COMPLETED, plan=Plan(goal=goal, steps=[]))

    monkeypatch.setattr("oapw.agents.runner.AgentRunner.run", fake_run)
    seen = {}

    def judge(prompt):
        seen["prompt"] = prompt
        ok = "Welcome, Admin" in prompt
        return CriterionJudgment(verdict="passed" if ok else "failed", confidence=0.9, explanation="saw greeting")

    def review(prompt):
        opposite = "The opposite is true" in prompt
        return ReviewJudgment(verdict="failed" if opposite else "passed", confidence=0.9)

    design = TestDesign(cases=[{"title": "Admin sees the dashboard", "type": "functional", "role": "admin",
                                "criteria": ["The dashboard greets the admin"]}])
    fake_llm(monkeypatch, design=design, judge=judge, review=review)
    task = service.create_task("dashboard", "qa", ["functional"])
    await dispatcher.dispatch_once()
    func = next(i for i in board.list_items(task.id) if i.agent_type == "functional")
    assert func.verdict == "passed", func.reason
    assert "Welcome, Admin" in seen["prompt"]


async def test_reviewer_can_fail_check_downgrades_a_vacuous_pass(acme, monkeypatch):
    async def fake_run(self, goal, page):
        return RunResult(goal=goal, status=RunStatus.COMPLETED, plan=Plan(goal=goal, steps=[]))

    monkeypatch.setattr("oapw.agents.runner.AgentRunner.run", fake_run)
    design = TestDesign(cases=[{"title": "Anything", "type": "functional", "criteria": ["The page looks fine"]}])
    # The model says "passed" to everything, including the opposite claim.
    fake_llm(monkeypatch, design=design, review=lambda p: ReviewJudgment(verdict="passed", confidence=0.95))
    task = service.create_task("vague", "qa", ["functional"])
    await dispatcher.dispatch_once()
    func = next(i for i in board.list_items(task.id) if i.agent_type == "functional")
    assert func.verdict == "unverified"
    crit = next(i for i in report.task_summary(task.id)["items"] if i["id"] == func.id)["criteria"][0]
    assert "can-fail" in crit["explanation"]


async def test_production_task_is_refused(acme):
    with pytest.raises(EnvError):
        service.create_task("anything", "prod")


def test_builtin_agents_registered():
    registry.load_builtin()
    assert {"orchestrator", "test_designer", "smoke", "functional", "api", "reviewer", "curator", "bug_reporter",
            "exploratory", "accessibility", "performance", "visual", "security", "cross_browser",
            "auditor"} <= set(registry.names())


async def test_security_performance_visual_on_the_fake_app(acme, monkeypatch):
    fake_llm(monkeypatch)
    task = service.create_task("quality", "qa", ["security", "performance", "visual"])
    await dispatcher.dispatch_once()
    items = {i.agent_type: i for i in board.list_items(task.id)}
    sec = report.task_summary(task.id)
    sec_crit = {c["criterion"]: c["verdict"] for i in sec["items"] if i["agent"] == "security" for c in i["criteria"]}
    assert sec_crit["a Content-Security-Policy is set"] == "failed"          # the fake app sets no headers
    assert sec_crit["error responses do not leak stack traces or internals"] == "passed"
    assert items["performance"].stage == "done" and items["visual"].stage == "done"
    kinds = {c.payload["kind"] for c in approvals.list_cards(kind="baseline")}
    assert kinds == {"performance", "visual"}                               # proposed, never adopted silently
    assert items["visual"].verdict == "unverified"

    # Approve the visual baseline; the next run compares against it and passes.
    for c in approvals.list_cards(kind="baseline", status="open"):
        approvals.answer(c.id, 1)
    task2 = service.create_task("visual again", "qa", ["visual"])
    await dispatcher.dispatch_once()
    vis = next(i for i in board.list_items(task2.id) if i.agent_type == "visual")
    assert vis.verdict == "passed", vis.reason


async def test_exploratory_finds_a_broken_page(acme, monkeypatch):
    from oapw.team.agents import exploratory
    moves = iter([exploratory._Next(action="navigate", value="/missing", reason="try a deep link"),
                  exploratory._Next(action="stop", reason="done")])

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is exploratory._Next:
            return next(moves)
        if schema is ReviewJudgment:
            return ReviewJudgment(verdict="failed", confidence=0.9, classification="real_bug")
        raise AssertionError(schema)

    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    task = service.create_task("explore the portal", "qa", ["exploratory"])
    await dispatcher.dispatch_once()
    exp = next(i for i in report.task_summary(task.id)["items"] if i["agent"] == "exploratory")
    broken = next(c for c in exp["criteria"] if c["criterion"].startswith("no broken pages"))
    assert broken["verdict"] == "failed" and "/missing" in broken["explanation"]
    assert exp["observations"] and "Screen map" in exp["observations"][0]["title"]


# ── Roles and access ──────────────────────────────────────────────────────────

def _with_roles(acme, matrix: bool = True):
    p = projects.get("acme")
    p.roles = [projects.Role("admin", "company administrator", can_access=["/admin", "Reports"] if matrix else [],
                             landing_path="/"),
               projects.Role("worker", "field worker", can_access=["/reports"] if matrix else [],
                             cannot_access=["/admin", "Admin"] if matrix else [])]
    p.personas = [projects.Persona("qa-admin", "qa", "admin@acme.test", role="admin"),
                  projects.Persona("qa-worker", "qa", "worker@acme.test", role="worker")]
    projects.save(p)
    projects.activate("acme")


def _criteria(task_id: str, agent: str) -> dict[str, str]:
    item = next(i for i in report.task_summary(task_id)["items"] if i["agent"] == agent)
    return {c["criterion"]: c["verdict"] for c in item["criteria"]}


async def test_access_matrix_is_enforced_per_role(acme, monkeypatch):
    _with_roles(acme)
    fake_llm(monkeypatch)
    task = service.create_task("roles", "qa", ["access"])
    await dispatcher.dispatch_once()
    crit = _criteria(task.id, "access")
    assert crit["[admin] can sign in"] == "passed" and crit["[worker] can sign in"] == "passed"
    assert crit["[admin] can open /admin"] == "passed"
    assert crit["[admin] sees 'Reports' in the menu"] == "passed"
    assert crit["[worker] is refused /admin"] == "passed"
    assert crit["[worker] does not see 'Admin'"] == "passed"
    assert crit["[admin] lands on /"] == "passed"
    smoke = _criteria(task.id, "smoke")
    assert smoke["test user 'qa-worker' (worker) can sign in"] == "passed"   # every user is checked


async def test_access_catches_a_page_a_role_should_not_open(acme, monkeypatch):
    _with_roles(acme)
    fake_llm(monkeypatch)
    monkeypatch.setitem(APP_FLAGS, "worker_can_open_admin", True)
    task = service.create_task("roles", "qa", ["access"])
    await dispatcher.dispatch_once()
    assert _criteria(task.id, "access")["[worker] is refused /admin"] == "failed"


async def test_role_discovery_finds_hidden_but_reachable_pages_and_learns_the_matrix(acme, monkeypatch):
    _with_roles(acme, matrix=False)
    fake_llm(monkeypatch)
    monkeypatch.setitem(APP_FLAGS, "worker_can_open_admin", True)
    task = service.create_task("discover", "qa", ["access"], {"discover": True})
    await dispatcher.dispatch_once()
    crit = _criteria(task.id, "access")
    assert crit["[worker] cannot open /admin (another role's page)"] == "failed"   # not in its menu, but opens
    card = next(c for c in approvals.list_cards(kind="role_map"))
    assert "/admin" in card.payload["roles"]["admin"]["can"]
    assert "/admin" not in card.payload["roles"]["worker"]["can"]

    approvals.answer(card.id, 1)
    from oapw.team import appliers
    appliers.register_all()
    approvals.apply_answered()
    learned = projects.get("acme")
    assert "/admin" in learned.role("admin").can_access and "/reports" in learned.role("worker").can_access


async def test_case_for_a_role_without_a_test_user_is_unverified_not_run_as_someone_else(acme, monkeypatch):
    _with_roles(acme)
    design = TestDesign(cases=[{"title": "Auditor views logs", "type": "functional", "role": "auditor",
                                "criteria": ["Logs are listed"]}])
    fake_llm(monkeypatch, design=design)
    task = service.create_task("audit logs", "qa", ["functional"])
    await dispatcher.dispatch_once()
    func = next(i for i in board.list_items(task.id) if i.agent_type == "functional")
    assert func.verdict == "unverified" and "auditor" in func.result["summary"]
