"""The second wave of agents: Automation Engineer, Story Reviewer, Bug Re-tester, Server logs, Coverage,
Email checker, Localization, Test management sync, Light load — and how the orchestrator, dispatcher,
watchers and approval cards tie them together."""

from __future__ import annotations

import asyncio
import json
import subprocess

import httpx
import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import agents as registry
from oapw.team import appliers, approvals, board, dispatcher, llm, suite
from oapw.team.agents.base import AgentContext
from oapw.team.config import agent_config
from oapw.team.envs import load_env
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import TeamLLM
from oapw.team.policy import Policy

REAL_CLIENT = httpx.Client
REAL_ASYNC = httpx.AsyncClient


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setattr(dispatcher, "_rag", lambda: None)
    reset_config()
    llm.reset()
    p = projects.create("acme", "Acme")
    p.environments = {"qa": projects.Environment("qa", "full", {"web": "https://qa.acme.test", "api": "https://api.qa.acme.test"})}
    projects.save(p)
    projects.activate("acme")
    registry.load_builtin()
    appliers._DONE = False
    appliers.register_all()
    yield tmp_path


def mock_http(monkeypatch, handler):
    """Route every httpx client through ``handler``."""
    t = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: REAL_CLIENT(*a, transport=t, **{x: y for x, y in k.items() if x != "transport"}))
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda *a, **k: REAL_ASYNC(*a, transport=t, **{x: y for x, y in k.items() if x != "transport"}))


def _ctx(agent: str, spec: dict | None = None, env: str = "qa", title: str = "T") -> AgentContext:
    task = board.create_task(title, env)
    item = board.add_item(task.id, agent, "x", spec or {})
    e = load_env(env)
    return AgentContext(task=task, item=item, env=e, policy=Policy(env=e, agent=agent), evidence=EvidenceBundle(item.id, 1, env, agent),
                        llm=TeamLLM(agent, "default"), config=agent_config(agent))


# ── Automation Engineer ───────────────────────────────────────────────────────

GOOD_SPEC = """import { test, expect } from '../fixtures';
import { JobsPage } from '../pages/jobs-page.page';
test('Create a job', async ({ page }) => {
  const jobs = new JobsPage(page);
  await page.goto('/jobs');
  await jobs.create('Fix the boiler');
  await expect(page.getByText('Job created')).toBeVisible();
});
"""
GOOD_PO = """import { type Page, type Locator, expect } from '@playwright/test';
export class JobsPage { constructor(readonly page: Page) {} async create(t: string) { await this.page.getByRole('button', { name: 'New job' }).click(); } }
"""


def test_generated_code_is_checked_and_can_be_broken_on_purpose():
    from oapw.team import automation
    hosts = frozenset({"qa.acme.test"})
    assert automation.check_code(GOOD_SPEC, GOOD_PO, hosts) == []
    bad = GOOD_SPEC.replace("'/jobs'", "'https://qa.acme.test/jobs'").replace("from '../fixtures'", "from '@playwright/test'")
    problems = automation.check_code(bad + "\nconst password = 'hunter22';", GOOD_PO, hosts)
    assert any("absolute URL" in p for p in problems) and any("fixtures" in p for p in problems)
    assert any("credential" in p for p in problems)
    assert any("outside the environment" in p for p in automation.check_code(GOOD_SPEC.replace("'/jobs'", "'https://evil.example/x'"), "", hosts))
    assert any("no assertion" in p for p in automation.check_code("import { test } from '../fixtures';", "", hosts))
    assert ".toBeHidden()" in automation.mutate(GOOD_SPEC)
    assert "__qa_agent_mutation__" in automation.mutate("await expect(x).toHaveText('Saved');")
    assert automation.mutate("await page.goto('/');") is None
    files = automation.scaffold("/login")
    assert {"package.json", "playwright.config.ts", "auth.setup.ts", "fixtures.ts", ".gitignore"} <= set(files)
    assert "E2E_PASSWORD" in files["auth.setup.ts"] and "password" not in files["playwright.config.ts"].lower().replace("e2e_password", "")
    assert json.loads(files["package.json"])["devDependencies"]["@playwright/test"] == automation.playwright_version()


@pytest.mark.parametrize("provider,url,expect_url,result", [
    ("github", "https://github.com/acme/e2e.git", "https://api.github.com/repos/acme/e2e/pulls", {"html_url": "https://github.com/acme/e2e/pull/7"}),
    ("gitlab", "https://gitlab.com/acme/qa/e2e.git", "https://gitlab.com/api/v4/projects/acme%2Fqa%2Fe2e/merge_requests",
     {"web_url": "https://gitlab.com/acme/qa/e2e/-/merge_requests/3"}),
    ("bitbucket", "https://bitbucket.org/acme/e2e.git", "https://api.bitbucket.org/2.0/repositories/acme/e2e/pullrequests",
     {"links": {"html": {"href": "https://bitbucket.org/acme/e2e/pull-requests/5"}}}),
    ("azure", "https://dev.azure.com/acme/Portal/_git/e2e", "https://dev.azure.com/acme/Portal/_apis/git/repositories/e2e/pullrequests",
     {"pullRequestId": 12}),
])
def test_pull_requests_on_every_provider(monkeypatch, provider, url, expect_url, result):
    from oapw.team import automation
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url).split("?")[0]
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json=result)
    mock_http(monkeypatch, handler)
    monkeypatch.setattr(projects, "scoped_secret", lambda slug, scope, key="token": "tok")
    repo = projects.AutomationRepo(provider=provider, repo_url=url, username="bot" if provider == "bitbucket" else "")
    pr = automation.open_pull_request(repo, "qa-agent/x", "E2E test: x", "body")
    assert seen["url"] == expect_url and pr.startswith("https://")
    assert "main" in json.dumps(seen["body"]) and "qa-agent/x" in json.dumps(seen["body"])
    assert automation.open_pull_request(projects.AutomationRepo(provider="git", repo_url=url), "b", "t", "x") == ""


def test_automation_agent_proposes_only_proven_tests(monkeypatch):
    from oapw.team import automation
    from oapw.team.agents import automation as agent_mod
    case = suite.add_case({"title": "Create a job", "steps": ["Open /jobs", "Click New job"], "criteria": ["Job created is visible"]})
    monkeypatch.setattr(automation, "prepare", lambda d, files, log=print: d.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(automation, "test_env", lambda env, role="": {"E2E_BASE_URL": "https://qa.acme.test"})
    monkeypatch.setattr(automation, "approved_code", lambda digest: True)   # owner approved this code
    runs = []

    async def run_spec(project_dir, spec_rel, env, repeat=1, **kw):
        runs.append((spec_rel, repeat))
        return ("__mutation__" not in spec_rel), "1 passed" if "__mutation__" not in spec_rel else "1 failed"
    monkeypatch.setattr(automation, "run_spec", run_spec)

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        return agent_mod.GeneratedTest(page_object_name="JobsPage", page_object_code=GOOD_PO, spec_code=GOOD_SPEC)
    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    ctx = _ctx("automation", {"suite_id": case.id})
    result = asyncio.run(agent_mod.AutomationEngineer().run(ctx))
    assert result.verdict == "passed" and runs[0][1] == 3 and "__mutation__" in runs[1][0]
    card = approvals.get(result.data["card"])
    assert card.kind == "automation_pr" and card.options[0].startswith("Keep")          # no repository configured
    assert set(card.payload["files"]) == {"pages/jobspage.page.ts", "specs/create-a-job.spec.ts"}

    # A test that cannot fail is never proposed.
    async def always_pass(project_dir, spec_rel, env, repeat=1, **kw):
        return True, "passed"
    monkeypatch.setattr(automation, "run_spec", always_pass)
    ctx2 = _ctx("automation", {"suite_id": case.id})
    assert asyncio.run(agent_mod.AutomationEngineer().run(ctx2)).verdict == "failed"
    assert any(c.criterion == "fails when an assertion is broken" and c.verdict == "failed" for c in ctx2.evidence.criteria)


def test_automation_card_commits_and_opens_a_pull_request(monkeypatch, tmp_path):
    from oapw.team import automation
    p = projects.current()
    p.automation = projects.AutomationRepo(provider="github", repo_url="https://github.com/acme/e2e.git")
    projects.save(p)
    projects.activate("acme")
    pushed = {}
    monkeypatch.setattr(automation, "commit_and_push", lambda repo, files, branch, message, log=print: pushed.update(
        files=files, branch=branch, message=message))
    monkeypatch.setattr(automation, "open_pull_request", lambda repo, branch, title, body: "https://github.com/acme/e2e/pull/9")
    q = approvals.ask("automation_pr", "automation", "t", "b", ["Commit and open a pull request", "Keep it in the local folder only", "Discard"],
                      payload={"case_id": "S1", "title": "Create a job", "files": {"specs/create-a-job.spec.ts": GOOD_SPEC},
                               "env": "qa", "project_dir": str(tmp_path)})
    approvals.answer(q, 1)
    out = approvals.apply_answered()[0][1]
    assert "pull/9" in out and pushed["branch"].startswith("qa-agent/create-a-job-s1")
    assert "playwright.config.ts" in pushed["files"] and "specs/create-a-job.spec.ts" in pushed["files"]
    assert automation.automated()["S1"]["pr_url"].endswith("/pull/9")


def test_commit_and_push_writes_only_inside_the_folder(tmp_path, monkeypatch):
    from oapw.team import automation
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("app")
    for cmd in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "init"], ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-C", str(seed), *cmd], check=True, capture_output=True)
    repo = projects.AutomationRepo(provider="git", repo_url=f"file://{origin}", author_name="QA", author_email="qa@example.com")
    monkeypatch.setattr(automation, "_auth_url", lambda r: r.repo_url)
    automation.commit_and_push(repo, {"specs/a.spec.ts": GOOD_SPEC, **automation.scaffold()}, "qa-agent/a", "test(e2e): a")
    files = subprocess.run(["git", "-C", str(origin), "ls-tree", "-r", "--name-only", "qa-agent/a"], capture_output=True, text=True).stdout
    assert "tests/e2e/specs/a.spec.ts" in files and "README.md" in files and "tests/e2e/playwright.config.ts" in files
    with pytest.raises(automation.AutomationError):
        automation.commit_and_push(repo, {"../../evil.txt": "x"}, "qa-agent/b", "bad")


# ── Story Reviewer, Bug Re-tester and the orchestrator ────────────────────────

def test_orchestrator_plans_story_reviews_and_bug_retests_on_their_own():
    from oapw.team.agents.orchestrator import Orchestrator
    ctx = _ctx("orchestrator", {"types": ["story_review"], "key": "ABC-1"})
    fu = asyncio.run(Orchestrator().run(ctx)).follow_ups
    assert [(f.agent_type, f.spec) for f in fu] == [("story_reviewer", {"key": "ABC-1"})]
    ctx = _ctx("orchestrator", {"types": ["bug_retest"], "bug": "ABC-9"})
    fu = asyncio.run(Orchestrator().run(ctx)).follow_ups
    assert [(f.agent_type, f.depends_on) for f in fu] == [("smoke", []), ("bug_retester", ["@0"])]
    ctx = _ctx("orchestrator", {"types": ["coverage"]})
    assert [f.agent_type for f in asyncio.run(Orchestrator().run(ctx)).follow_ups] == ["coverage"]
    ctx = _ctx("orchestrator", {"types": ["automation"], "suite_ids": ["S1", "S2"]})
    fu = asyncio.run(Orchestrator().run(ctx)).follow_ups
    assert [f.agent_type for f in fu if f.agent_type == "automation"] == ["automation", "automation"]


def test_story_review_becomes_a_comment_only_with_approval(monkeypatch):
    from oapw.team import jira_file
    from oapw.team.agents import orchestrator
    from oapw.team.agents import story_reviewer as sr

    async def ticket(key, refresh=False):
        return "ABC-1: As a manager I can approve timesheets. It should be fast."
    monkeypatch.setattr(orchestrator, "fetch_ticket", ticket)

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        return sr.StoryReview(readiness=40, summary="Needs criteria", findings=[
            sr.Finding(kind="untestable", text="'fast' is not measurable"), sr.Finding(kind="missing_criteria", text="No rejection path")],
            suggested_criteria=["Given a submitted timesheet, when the manager rejects it, then the worker sees why"])
    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    result = asyncio.run(sr.StoryReviewer().run(_ctx("story_reviewer", {"key": "ABC-1"})))
    assert result.verdict == "failed"
    card = approvals.get(result.data["card"])
    assert "Not testable as written" in card.body and "Suggested acceptance criteria" in card.body
    posted = []
    monkeypatch.setattr(jira_file, "add_comment", lambda p, key, text: posted.append((key, text)) or key)
    approvals.answer(card.id, 1, note="Agreed with QA")
    assert approvals.apply_answered()[0][1] == "comment posted on ABC-1"
    assert posted[0][0] == "ABC-1" and posted[0][1].endswith("Agreed with QA")


def test_bug_retest_reuses_the_case_that_found_it_and_reports_even_when_it_fails(monkeypatch):
    from oapw.team.agents import bug_retester as br
    from oapw.team.agents import orchestrator
    from oapw.team.store import connect, now

    async def ticket(key, refresh=False):
        return "ABC-7 Saving a job fails"
    monkeypatch.setattr(orchestrator, "fetch_ticket", ticket)
    t = board.create_task("Jobs", "qa")
    original = board.add_item(t.id, "functional", "TC1", {"case": {"title": "Save a job", "steps": ["Save"], "criteria": ["Saved"]}})
    conn = connect()
    conn.execute("INSERT INTO filed_bugs (key, card_id, task_id, item_id, env, filed_at) VALUES (?,?,?,?,?,?)",
                 ("ABC-7", "Q1", t.id, original.id, "qa", now()))
    conn.close()
    suite.add_case({"title": "Save a job with notes", "criteria": ["Saving a job keeps the notes"]})
    plan = asyncio.run(br.BugRetester().run(_ctx("bug_retester", {"bug": "ABC-7"})))
    kinds = [f.agent_type for f in plan.follow_ups]
    assert kinds[0] == "functional" and kinds[-1] == "bug_retester" and plan.follow_ups[0].spec["retest_of"] == "ABC-7"
    report_spec = plan.follow_ups[-1].spec
    assert report_spec["always"] and report_spec["phase"] == "report"

    t2 = board.create_task("Re-test ABC-7", "qa")
    rerun = board.add_item(t2.id, "functional", "Re-test", {})
    board.move(rerun.id, "done", "t", "x", verdict="failed")
    report = board.add_item(t2.id, "bug_retester", "report", {"bug": "ABC-7", "phase": "report", "always": True,
                                                              "rerun": rerun.id, "near": []}, [rerun.id])
    assert dispatcher._dependency_state(board.get_item(report.id))[0] == "ready"       # runs although the re-run failed
    ctx = _ctx("bug_retester", {"bug": "ABC-7", "phase": "report", "rerun": rerun.id, "near": []})
    out = br.BugRetester()._report(ctx)
    assert out.verdict == "failed" and "Still failing" in approvals.get(out.data["card"]).body


def test_watchers_start_reviews_and_retests_once_per_change(monkeypatch):
    from oapw.team import stories
    from oapw.team.store import connect, now
    p = projects.current()
    p.stories.review_statuses = ["Ready for Development"]
    p.stories.retest_bugs = True
    projects.save(p)
    projects.activate("acme")

    async def search(jql=None, limit=50):
        return [{"key": "ABC-2", "updated": "2026-12-16T01:00", "status": "Ready for Development"}]
    monkeypatch.setattr(stories, "search", search)
    assert len(asyncio.run(stories.review_tick())) == 1 and asyncio.run(stories.review_tick()) == []
    conn = connect()
    conn.execute("INSERT INTO filed_bugs (key, card_id, env, filed_at) VALUES ('ABC-7', 'Q1', 'qa', ?)", (now(),))
    conn.close()

    async def jira_search(jql, fields=None, limit=50):
        assert "key in (ABC-7)" in jql and '"Ready for QA"' in jql
        return [{"key": "ABC-7", "fields": {"updated": "2026-12-16T02:00"}}], "https://x"
    monkeypatch.setattr(stories, "jira_search", jira_search)
    created = asyncio.run(stories.retest_tick())
    assert len(created) == 1 and board.list_items(created[0])[0].spec["types"] == ["bug_retest"]
    assert asyncio.run(stories.retest_tick()) == []


# ── Dispatcher hooks ──────────────────────────────────────────────────────────

def test_failed_tests_get_server_logs_and_runs_get_automation_and_publishing():
    p = projects.current()
    p.environments["qa"].logs = projects.LogSource(type="seq", url="https://seq.qa.acme.test")
    p.test_management = projects.TestManagement(type="zephyr", project_key="ABC")
    projects.save(p)
    projects.activate("acme")
    t = board.create_task("Jobs", "qa")
    board.update_task(t.id, plan={"automate_after": True})
    ok = board.add_item(t.id, "functional", "TC1", {"case": {"title": "a"}})
    bad = board.add_item(t.id, "functional", "TC2", {"case": {"title": "b"}})
    board.move(ok.id, "done", "t", "", verdict="passed")
    board.move(bad.id, "done", "t", "", verdict="failed")
    dispatcher._on_final(bad.id)
    dispatcher._on_final(bad.id)
    logs = [i for i in board.list_items(t.id) if i.agent_type == "server_logs"]
    assert len(logs) == 1 and logs[0].spec["target"] == bad.id
    board.move(logs[0].id, "done", "t", "", verdict="passed")
    dispatcher._post_task_items()
    curator = next(i for i in board.list_items(t.id) if i.agent_type == "curator")
    board.move(curator.id, "done", "t", "", verdict="passed")
    dispatcher._post_task_items()
    dispatcher._post_task_items()
    kinds = [i.agent_type for i in board.list_items(t.id)]
    assert kinds.count("automation") == 1 and kinds.count("tms_sync") == 1
    auto = next(i for i in board.list_items(t.id) if i.agent_type == "automation")
    assert auto.spec["source_item"] == ok.id


# ── Server logs ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind,response,extra", [
    ("seq", [{"Timestamp": "2026-12-16T01:00:01Z", "Level": "Error", "RenderedMessage": "Saving job failed",
              "Exception": "NullReferenceException at JobService.Save", "Properties": [{"Name": "RequestPath", "Value": "/api/jobs"}]}], {}),
    ("appinsights", {"tables": [{"columns": [{"name": "timestamp"}, {"name": "itemType"}, {"name": "message"}, {"name": "where"}],
                                 "rows": [["2026-12-16T01:00:01Z", "exception", "NullReferenceException at JobService.Save", "POST Jobs/Save"]]}]},
     {"app_id": "app-1"}),
    ("elastic", {"hits": {"hits": [{"_source": {"@timestamp": "2026-12-16T01:00:01Z", "log": {"level": "error"},
                                                "message": "NullReferenceException at JobService.Save"}}]}}, {"index": "logs-*"}),
    ("loki", {"data": {"result": [{"stream": {"app": "jobs"}, "values": [["1797300000000000000", "ERROR NullReferenceException at JobService.Save"]]}]}}, {}),
])
def test_server_log_providers(monkeypatch, kind, response, extra):
    from oapw.team import logs
    mock_http(monkeypatch, lambda request: httpx.Response(200, json=response))
    src = projects.LogSource(type=kind, url="https://logs.qa.acme.test", **extra)
    found = asyncio.run(logs.fetch(src, "key", "2026-12-16T01:59:00", "2026-12-16T02:01:00"))
    assert found and "NullReferenceException" in found[0]["message"]


# ── Coverage ──────────────────────────────────────────────────────────────────

def test_coverage_compares_known_and_tested_and_ranks_gaps(monkeypatch):
    from oapw.team.agents import coverage as cov
    from oapw.team.store import team_dir
    assert cov.template("https://api.x/api/Jobs/123/notes?x=1") == "/api/jobs/{id}/notes"
    assert cov.template("/api/jobs/{jobId}") == "/api/jobs/{id}"
    (team_dir() / "openapi").mkdir(exist_ok=True)
    (team_dir() / "openapi" / "qa.json").write_text(json.dumps({"endpoints": ["GET /api/jobs", "GET /api/jobs/{id}", "DELETE /api/jobs/{id}"]}))
    monkeypatch.setattr(cov, "code_endpoints", lambda: {"POST /api/invoices"})
    monkeypatch.setattr(suite, "changed_files", lambda days: ["src/Invoices/InvoiceController.cs"])
    suite.add_case({"title": "List jobs", "api": {"method": "GET", "path": "/api/jobs"}})
    result = asyncio.run(cov.CoverageAnalyst().run(_ctx("coverage")))
    card = approvals.get(result.data["card"])
    assert card.kind == "coverage_gaps" and card.payload["gaps"][0] == "POST /api/invoices"      # changed code ranks first
    assert "GET /api/jobs" not in card.payload["gaps"]
    approvals.answer(card.id, 1)
    assert "will design tests" in approvals.apply_answered()[0][1]


def test_csharp_routes_are_found_in_the_code_knowledge_base(monkeypatch):
    from oapw.team.agents import coverage as cov

    class Col:
        def get(self, **kw):
            return {"documents": ['[Route("api/[controller]")]\npublic class JobsController {\n[HttpGet("{id}")]\n[HttpPost]\n}',
                                  "GET /api/health\nPOST /api/login"],
                    "metadatas": [{"chunk_type": "class", "name": "JobsController"}, {"chunk_type": "api_routes"}]}

    class Store:
        def _get_collection(self):
            return Col()
    monkeypatch.setattr("oapw.knowledge.vector_store.get_knowledge_store", lambda: Store())
    assert cov.code_endpoints() == {"GET /api/jobs/{id}", "POST /api/jobs", "GET /api/health", "POST /api/login"}


# ── Email, localization, test management, load ────────────────────────────────

def test_mailpit_messages_and_email_expectations(monkeypatch):
    import datetime as dt

    from oapw.team import mailbox

    def handler(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"messages": [{"ID": "m1", "Created": "2099-01-01T00:00:00Z"}]})
        return httpx.Response(200, json={"Subject": "You are invited", "Text": "Hi, join here: https://qa.acme.test/invite/abc",
                                         "HTML": ""})
    mock_http(monkeypatch, handler)
    box = projects.Mailbox(type="mailpit", url="http://mailpit.local:8025")
    msgs = asyncio.run(mailbox.messages(box, "", "a@acme.test", dt.datetime.now(dt.UTC)))
    assert msgs[0]["subject"] == "You are invited" and msgs[0]["links"] == ["https://qa.acme.test/invite/abc"]
    from oapw.team.agents.models import TestCase
    tc = TestCase.model_validate({"title": "Invite", "email": {"to": "{user}", "subject_contains": "invited", "body_contains": "join"}})
    assert tc.email and tc.email.body_contains == ["join"]


def test_email_check_agent(monkeypatch):
    from oapw.team import mailbox
    from oapw.team.agents import email_check
    p = projects.current()
    p.mailbox = projects.Mailbox(type="mailpit", url="http://mailpit.local")
    p.personas = [projects.Persona("qa-admin", "qa", "admin@acme.test", "admin")]
    projects.save(p)
    projects.activate("acme")

    async def messages(box, secret, to, since, limit=10):
        assert to == "admin@acme.test"
        return [{"subject": "Reset your password", "body": "Click the link to reset", "links": ["https://elsewhere.example/reset/1"],
                 "received": "now", "to": to}]
    monkeypatch.setattr(mailbox, "messages", messages)
    case = {"title": "Reset", "role": "admin", "email": {"to": "{user}", "subject_contains": "reset", "body_contains": ["reset"],
                                                         "link_contains": "/reset/"}}
    ctx = _ctx("email_check", {"case": case})
    result = asyncio.run(email_check.EmailCheck().run(ctx))
    verdicts = {c.criterion: c.verdict for c in ctx.evidence.criteria}
    assert verdicts["an email reaches admin@acme.test"] == "passed" and verdicts["email says 'reset'"] == "passed"
    assert verdicts["the '/reset/' link opens"] == "unverified"         # outside the environment: never opened
    assert result.verdict == "unverified"


def test_localization_checks():
    from oapw.team.agents import localization as loc
    assert loc.raw_keys(["Save", "common.button.save", "Hello {{name}}", "Visit acme.com", "Total: %s"]) == \
        ["common.button.save", "{{name}}", "%s"]
    assert loc.same_share(["Save", "Cancel", "Jobs"], ["Enregistrer", "Cancel", "Jobs"]) == pytest.approx(2 / 3)


def test_zephyr_publishing_creates_cases_once(monkeypatch):
    from oapw.team import tms
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v2/testcases":
            return httpx.Response(201, json={"key": f"ABC-T{len([c for c in calls if c[1] == '/v2/testcases'])}"})
        if request.url.path == "/v2/testcycles":
            return httpx.Response(201, json={"key": "ABC-R1"})
        return httpx.Response(201, json={})
    mock_http(monkeypatch, handler)
    monkeypatch.setattr(projects, "scoped_secret", lambda slug, scope, key="token": "tok")
    p = projects.current()
    p.test_management = projects.TestManagement(type="zephyr", project_key="ABC")
    t = board.create_task("Jobs", "qa")
    rows = [{"title": "Save a job", "steps": ["Save"], "criteria": ["Saved"], "verdict": "passed", "summary": "ok"}]
    assert "ABC-R1" in tms.publish(p, t, rows)
    assert tms.publish(p, t, rows)
    assert sum(1 for c in calls if c[1] == "/v2/testcases") == 1            # the second run reuses the case
    assert sum(1 for c in calls if c[1] == "/v2/testexecutions") == 2


def test_load_is_opt_in_and_p95():
    from oapw.team.agents import load
    assert load.p95([100.0] * 30 + [900.0] * 3) > 100 and load.p95([5.0, 7.0]) == 7.0
    result = asyncio.run(load.LightLoad().run(_ctx("load")))
    assert result.verdict == "unverified" and "not allowed" in result.summary


def test_coder_model_falls_back_to_judge_then_default(monkeypatch):
    from oapw.team import llm as team_llm

    class Ollama:
        def __init__(self, models):
            self.models = models

        async def list_models(self):
            return self.models

    async def model(models):
        team_llm.reset()
        return (await TeamLLM("automation", ollama=Ollama(models)).route())[0]
    assert asyncio.run(model(["qwen2.5:7b", "qwen2.5:3b"])) == "qwen2.5:7b"
    assert asyncio.run(model(["qwen2.5:3b"])) == "qwen2.5:3b"
    assert asyncio.run(model(["qwen2.5-coder:7b"])) == "qwen2.5-coder:7b"


# ── Code sync follows the configured address ──────────────────────────────────

def test_code_sync_fetches_from_the_configured_url_not_an_old_origin(tmp_path):
    from oapw.core.config import get_config
    from oapw.enterprise.code_ingest import CodeIngestor, RepoConfig
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "qa", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)

    def commit(msg):
        (work / "a.ts").write_text(msg)
        for cmd in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", msg], ["push", "-q", "origin", "HEAD:qa"]):
            subprocess.run(["git", "-C", str(work), *cmd], check=True, capture_output=True)
    commit("v1")
    cache = get_config().data_dir / "repos" / "app"
    subprocess.run(["git", "clone", "-q", "-b", "qa", str(origin), str(cache)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(cache), "remote", "set-url", "origin", "git@moved-host.invalid:acme/app.git"], check=True)
    commit("v2")
    ing = CodeIngestor(store=object())
    local = ing._ensure_local_repo(RepoConfig(url=f"file://{origin}", branch="qa", name="app"))
    assert (local / "a.ts").read_text() == "v2"
    assert subprocess.run(["git", "-C", str(local), "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip() \
        == f"file://{origin}"


async def test_jira_search_follows_pages(monkeypatch):
    from oapw.team import stories

    total = 230
    sent = []

    class Resp:
        def __init__(self, data, code=200):
            self._data, self.status_code, self.text = data, code, ""

        def json(self):
            return self._data

    class Http:
        async def post(self, path, json):
            sent.append((path, json.get("maxResults"), json.get("nextPageToken")))
            start = int(json.get("nextPageToken") or 0)
            n = json["maxResults"]
            batch = [{"key": f"ABC-{i}", "fields": {}} for i in range(start, min(start + n, total))]
            nxt = start + n
            return Resp({"issues": batch, "nextPageToken": str(nxt) if nxt < total else None, "isLast": nxt >= total})

    class Client:
        _base_url = "https://acme.atlassian.net"

        def _get_http(self):
            return Http()

        async def close(self):
            pass

    monkeypatch.setattr(stories, "_client", lambda: Client())
    issues, site = await stories.jira_search("project = ABC", ["summary"], 500)
    assert len(issues) == 230 and len({i["key"] for i in issues}) == 230
    assert [s[1] for s in sent] == [100, 100, 100] and sent[1][2] == "100"
    sent.clear()
    issues, _ = await stories.jira_search("project = ABC", ["summary"], 150)
    assert len(issues) == 150 and [s[1] for s in sent] == [100, 50]


async def test_ollama_generate_streams_and_reports_errors(monkeypatch):
    import httpx
    from oapw.core import ollama_client as oc

    lines = [{"response": '{"a":'}, {"response": " 1}"}, {"response": "", "done": True}]

    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        if body["prompt"] == "boom":
            return httpx.Response(200, content=b'{"error":"model not found"}\n')
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())

    real = httpx.AsyncClient
    monkeypatch.setattr(oc.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    client = oc.OllamaClient(base_url="http://ollama.test", timeout=5)
    assert await client.generate("hi") == '{"a": 1}'
    with pytest.raises(oc.OllamaError, match="model not found"):
        await client.generate("boom")
