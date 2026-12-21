"""Advanced features: duplicates, likely causes, lessons, deploy watcher, digest, OpenAPI contract,
release scoring, environment diff, recording, test data, cross-user data, recordings, bundles."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import subprocess

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import appliers, approvals, board, dispatcher, llm, suite
from oapw.team.agents.base import AgentContext
from oapw.team.config import agent_config
from oapw.team.envs import load_env
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import TeamLLM
from oapw.team.policy import Policy


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setattr(dispatcher, "_rag", lambda: None)
    reset_config()
    llm.reset()
    p = projects.create("acme", "Acme")
    p.environments = {
        "qa": projects.Environment("qa", "full", {"web": "https://qa.acme.test", "api": "https://api.qa.acme.test"}),
        "uat": projects.Environment("uat", "read_mostly", {"web": "https://uat.acme.test", "api": "https://api.uat.acme.test"}),
    }
    projects.save(p)
    projects.activate("acme")
    appliers._DONE = False
    appliers.register_all()
    yield tmp_path


def _ctx(agent: str = "bug_reporter", env: str = "qa") -> AgentContext:
    task = board.create_task("T", env)
    item = board.add_item(task.id, agent, "x", {})
    e = load_env(env)
    return AgentContext(task=task, item=item, env=e, policy=Policy(env=e, agent=agent), evidence=EvidenceBundle(item.id, 1, env, agent),
                        llm=TeamLLM(agent, "default"), config=agent_config(agent))


# ── Duplicate check ───────────────────────────────────────────────────────────

def test_duplicates_rank_by_similarity_and_hide_weak_matches(monkeypatch):
    from oapw.team import duplicates

    class Snip:
        def __init__(self, key, title, score, kind="Bug", status="To Do"):
            self.id, self.title, self.score, self.url = f"jira:{key}", title, score, f"https://j/browse/{key}"
            self.metadata = {"issue_type": kind, "jira_key": key, "status": status, "title": title}

    ctx = _ctx()

    async def snippets(q, top_k=None, source=None):
        return [Snip("ABC-1", "Save button does nothing on job form", 0.91), Snip("ABC-2", "Old closed", 0.95, status="Done"),
                Snip("ABC-3", "A story", 0.99, kind="Story"), Snip("ABC-4", "Unrelated", 0.3)]
    monkeypatch.setattr(ctx, "kb_snippets", snippets)
    p = projects.current()
    p.knowledge.connectors = [projects.ConnectorConfig("jira", "jira")]
    projects.save(p)

    async def live(summary, key="", limit=8):
        return [{"key": "ABC-9", "summary": "Job form save button broken", "status": "Open", "url": "u", "source": "jira",
                 "score": None, "text": "clicking save on the job form does nothing"}]
    monkeypatch.setattr(duplicates, "live_jira", live)
    monkeypatch.setattr("oapw.knowledge.embeddings.get_embedding_service", lambda: (_ for _ in ()).throw(RuntimeError("no ollama")))
    found = asyncio.run(duplicates.find(ctx, "[qa] Save button on the job form does nothing", "clicking save does nothing"))
    keys = [f["key"] for f in found]
    assert keys[0] in ("ABC-1", "ABC-9") and "ABC-1" in keys and "ABC-2" not in keys and "ABC-3" not in keys and "ABC-4" not in keys
    assert [f["score"] for f in found] == sorted((f["score"] for f in found), reverse=True)
    assert "ABC-9" in keys and all(f["score"] >= duplicates.SHOW_SCORE for f in found)
    assert duplicates.keywords("[qa] The Save button fails on the job form") == ["save", "button", "job", "form"]


def test_bug_card_comment_on_existing_issue_and_lessons(monkeypatch):
    from oapw.team import jira_file, lessons
    calls = []
    monkeypatch.setattr(jira_file, "comment_bug", lambda p, key, payload: calls.append(("comment", key)) or key)
    monkeypatch.setattr(jira_file, "file_bug", lambda p, payload: calls.append(("file", "")) or "ABC-100")
    payload = {"summary": "s", "description": "d", "comment_on": "ABC-1", "criterion": "Saving a job shows a confirmation",
               "observed": "nothing happened"}
    q = approvals.ask("bug_draft", "bug_reporter", "s", "b", ["File it in Jira as a new bug", "Add to ABC-1 as a comment (same problem)", "Discard"],
                      payload=payload)
    approvals.answer(q, 2)
    assert approvals.apply_answered()[0][1] == "added as a comment to ABC-1"
    q2 = approvals.ask("bug_draft", "bug_reporter", "s2", "b", ["File it in Jira", "Discard"], payload={**payload, "comment_on": ""})
    approvals.answer(q2, 2, note="expected: the confirmation is a toast")
    assert approvals.apply_answered()[0][1].startswith("not filed")
    assert calls == [("comment", "ABC-1")]
    kinds = [x["kind"] for x in lessons.list_all()]
    assert kinds == ["not_a_bug", "real_bug"]


# ── Lessons and owner overrides ───────────────────────────────────────────────

def test_lessons_similarity_prompt_and_override():
    from oapw.team import lessons
    lessons.add("verdict", "The job list shows the customer name", "passed", "Customer: ACME", "the name is in the second column", "W1")
    lessons.add("not_a_bug", "Invoice totals include VAT", "passed", "", "VAT is shown separately by design", "Q1")
    found = lessons.similar("The job list shows each customer's name")
    assert [x["criterion"] for x in found] == ["The job list shows the customer name"]
    assert "second column" in lessons.as_prompt(found) and lessons.similar("Completely different words here") == []

    task = board.create_task("T", "qa")
    item = board.add_item(task.id, "functional", "x", {})
    ev = EvidenceBundle(item.id, 1, "qa", "functional")
    (ev.dir / "shots").mkdir(exist_ok=True)
    ev.record("Saving shows a confirmation", "failed", [], "no toast seen", method="llm")
    ev.save()
    board.move(item.id, "done", "test", "x", verdict="failed", evidence_dir=str(ev.dir))
    with pytest.raises(ValueError):
        lessons.override(item.id, "Saving shows a confirmation", "passed", "")
    moved = lessons.override(item.id, "Saving shows a confirmation", "passed", "the toast disappears after 1 s")
    assert moved.verdict == "passed" and moved.result["overrides"]["Saving shows a confirmation"]["was"] == "failed"
    from oapw.team.report import task_summary
    crit = task_summary(task.id)["items"][0]["criteria"][0]
    assert crit["verdict"] == "passed" and crit["owner"]["note"].startswith("the toast")
    assert lessons.list_all()[0]["kind"] == "verdict"


# ── Likely cause ──────────────────────────────────────────────────────────────

def test_likely_cause_ranks_commits_touching_the_failing_feature(tmp_path, monkeypatch):
    from oapw.core.config import get_config
    from oapw.team import causes
    repo = get_config().data_dir / "repos" / "web"
    (repo / "src" / "invoices").mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, check=True)  # noqa: E731
    run("init", "-q")
    run("config", "user.email", "dev@example.com")
    run("config", "user.name", "Dev One")
    (repo / "src" / "invoices" / "InvoiceTotals.ts").write_text("export const total = 1")
    run("add", ".")
    run("commit", "-q", "-m", "Change invoice totals rounding")
    (repo / "README.md").write_text("docs")
    run("add", ".")
    run("commit", "-q", "-m", "Docs")

    ev = EvidenceBundle("W77", 1, "qa", "functional")
    ev.http("GET", "https://api.qa.acme.test/api/invoices/1234/totals", 500, None, "error")
    ev.console("console.error: TypeError in InvoiceTotals")
    sig = causes.signals(ev.dir, [{"criterion": "Invoice totals are correct", "verdict": "failed", "explanation": "500"}])
    assert "/api/invoices/1234/totals" in sig["paths"] and sig["server_errors"]
    commits = causes.recent_commits(7)
    assert {c["subject"] for c in commits} == {"Change invoice totals rounding", "Docs"}
    ranked = asyncio.run(causes.rank(sig, commits))
    assert ranked[0]["subject"] == "Change invoice totals rounding" and ranked[0]["why"]
    assert "Dev One" in causes.as_text({"days": 7, "likely": ranked})


# ── Deploy watcher ────────────────────────────────────────────────────────────

def test_version_parsing_and_bundle_fingerprint():
    from oapw.team import deploys
    assert deploys.parse_version('{"build": {"version": "2.14.3"}}', "build.version") == "2.14.3"
    assert deploys.parse_version('{"app": {"buildNumber": 812}}') == "812"
    assert deploys.parse_version("Version: 1.2.3 (abc)", r"Version: ([\d.]+)") == "1.2.3"
    assert deploys.parse_version("2.0.1\n") == "2.0.1"
    with pytest.raises(deploys.VersionError):
        deploys.parse_version("{}", "build.version")
    a = deploys.asset_fingerprint('<script src="/main.4f9c.js"></script><link href="/app.css?v=1">', "https://qa.acme.test/")
    b = deploys.asset_fingerprint('<script src="/main.77aa.js"></script><link href="/app.css?v=1">', "https://qa.acme.test/")
    assert a != b and a.startswith("assets:")


def test_deploy_watcher_baseline_then_new_build_starts_a_run(monkeypatch):
    from oapw.team import deploys
    p = projects.current()
    p.environments["qa"].deploy_watch = True
    projects.save(p)
    projects.activate("acme")
    versions = iter(["1.0", "1.0", "1.1"])

    async def fake(env):
        return next(versions), "test"
    monkeypatch.setattr(deploys, "read_version", fake)
    assert asyncio.run(deploys.tick()) == []                  # baseline
    assert asyncio.run(deploys.tick()) == []                  # unchanged
    created = asyncio.run(deploys.tick())
    assert len(created) == 1
    task = board.get_task(created[0])
    assert task.title == "New build on qa: 1.1"
    plan = board.list_items(task.id)[0]
    assert plan.spec["types"] == ["regression"] and plan.spec["since_days"] == 2
    assert deploys.history()[0]["task_id"] == task.id


# ── Daily digest ──────────────────────────────────────────────────────────────

def test_digest_waits_for_approval_then_sends(monkeypatch):
    from oapw.team import digest
    p = projects.current()
    p.notify = projects.NotifyConfig(daily_at="08:30", weekdays_only=False, teams=True)
    projects.save(p)
    projects.activate("acme")
    monkeypatch.setattr(digest, "channels", lambda: ["teams"])
    sent = []
    monkeypatch.setattr(digest, "send", lambda title, text, where: sent.append((title, where)) or "sent to Teams")
    board.create_task("Checkout works", "qa")
    assert digest.tick(at=dt.datetime(2026, 12, 16, 8, 0)) == ""            # before the time
    out = digest.tick(at=dt.datetime(2026, 12, 16, 8, 31))
    assert out.startswith("digest card")
    assert digest.tick(at=dt.datetime(2026, 12, 16, 9, 0)) == ""            # once a day
    card = approvals.list_cards(kind="digest")[0]
    assert "Checkout works" in card.body and "Will be sent to: teams" in card.body
    assert sent == []
    approvals.answer(card.id, 1)
    approvals.apply_answered()
    assert sent and sent[0][1] == ["teams"]


# ── OpenAPI ───────────────────────────────────────────────────────────────────

SPEC = {
    "openapi": "3.0.1", "info": {"version": "7"}, "servers": [{"url": "/api"}],
    "paths": {
        "/jobs": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
            "type": "array", "items": {"$ref": "#/components/schemas/Job"}}}}}}}},
        "/jobs/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True, "example": 42}],
                               "responses": {"2XX": {"description": "ok"}, "404": {"description": "no"}}}},
        "/secret/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True}], "responses": {"200": {}}}},
    },
    "components": {"schemas": {"Job": {"type": "object", "required": ["id", "status"], "properties": {
        "id": {"type": "integer"}, "status": {"type": "string", "enum": ["open", "done"]},
        "customer": {"type": "string", "nullable": True}}}}},
}


def test_openapi_operations_examples_and_validation():
    from oapw.team import openapi
    spec = openapi.load(json.dumps(SPEC))
    assert openapi.summary(spec) == ["GET /jobs", "GET /jobs/{id}", "GET /secret/{id}"]
    ops = {o["path"]: o for o in openapi.operations(spec)}
    assert openapi.fill(spec, ops["/jobs/{id}"]) == ("/jobs/42", "")
    assert openapi.fill(spec, ops["/secret/{id}"]) is None
    assert openapi.base_path(spec) == ("", "/api")
    assert openapi.documented(ops["/jobs/{id}"]["responses"], 204) and not openapi.documented(ops["/jobs"]["responses"], 500)
    schema = openapi.response_schema(spec, ops["/jobs"]["responses"], 200)
    assert openapi.validate(spec, schema, [{"id": 1, "status": "open", "customer": None}]) == []
    problems = openapi.validate(spec, schema, [{"id": "1", "status": "lost"}])
    assert any("expected integer" in x for x in problems) and any("not one of" in x for x in problems)
    assert any("missing required 'status'" in x for x in openapi.validate(spec, schema, [{"id": 1}]))
    with pytest.raises(ValueError):
        openapi.load('{"hello": 1}')
    assert openapi.load("openapi: 3.0.0\npaths: {}\n")["openapi"] == "3.0.0"


# ── Release scoring ───────────────────────────────────────────────────────────

def test_release_score_and_call():
    from oapw.team import release
    run = lambda p, f: {"task": "T1", "status": "done" if not f else "failed", "passed": p, "failed": f, "unverified": 0}  # noqa: E731
    stories = [{"run": run(5, 0)}, {"run": run(4, 0)}]
    reg = {"cases": 10, "passed": 10, "failed": 0}
    good = release.score(stories, [], reg)
    assert good["story_count"] == 2
    assert good["call"] == "GO" and good["score"] == 100
    risky = release.score(stories + [{"run": None}], [{"priority": "Highest"}], reg)
    assert risky["call"] != "GO" and any("blocker" in r for r in risky["reasons"])
    bad = release.score([{"run": run(1, 4)}, {"run": None}, {"run": None}], [{"priority": "High"}] * 3, {"cases": 4, "passed": 1, "failed": 3})
    assert bad["call"] == "NO-GO"
    html = release.to_html({**good, "version": "2026.12", "env": "qa", "generated": "2026-12-16T09:00", "stories": [],
                            "bugs": [], "regression": reg, "pending_drafts": 0})
    assert "GO" in html and "2026.12" in html


# ── Environment comparison ────────────────────────────────────────────────────

def test_environment_diff_flags_what_a_tester_would_notice():
    from oapw.team import compare
    base = {"status": 200, "final": "/", "title": "Home", "headings": ["Jobs"], "menu": ["Jobs", "Reports"], "errors": [], "scripts": ["/a.js"], "ms": 500}
    a = {"pages": {"/": base, "/reports": {**base, "final": "/reports"}}}
    b = {"pages": {"/": {**base, "menu": ["Jobs"], "scripts": ["/b.js"], "ms": 2500},
                   "/reports": {**base, "status": 403, "final": "/denied", "errors": ["TypeError"]}}}
    d = compare.diff(a, b)
    what = {(x["page"], x["what"]) for x in d}
    assert ("/", "menu items only here") in what and ("/", "front-end build (script bundles)") in what
    assert ("/", "load time (ms)") in what
    assert ("/reports", "HTTP status") in what and ("/reports", "ends up at") in what and ("/reports", "script errors") in what
    assert next(x for x in d if x["what"] == "HTTP status")["severity"] == "high"


# ── Recording a flow ──────────────────────────────────────────────────────────

CODEGEN = '''
async def run(playwright: Playwright) -> None:
    browser = await playwright.chromium.launch(headless=False)
    context = await browser.new_context(storage_state="/tmp/session.json")
    page = await context.new_page()
    await page.goto("https://qa.acme.test/jobs")
    await page.get_by_role("button", name="New job").click()
    await page.get_by_label("Customer").fill("ACME")
    await page.get_by_label("Password").fill("hunter2")
    await page.get_by_label("Priority").select_option("High")
    await page.get_by_label("Urgent").check()
    await page.get_by_role("button", name="Save").click()
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_text("Job created")).to_be_visible()
    await expect(page.locator("#status")).to_have_text("Open")
'''


def test_recording_becomes_plain_steps_and_checks():
    from oapw.team import recorder
    steps, checks = recorder.to_steps(CODEGEN)
    assert steps == ["Open /jobs", 'Click the "New job" button', 'Type "ACME" into the "Customer" field',
                     'Type "<password>" into the "Password" field', 'Choose "High" in the "Priority" field',
                     'Tick the "Urgent" field', 'Click the "Save" button']
    assert checks == ['"Job created" is visible', 'the element "#status" shows "Open"']


def test_recorded_flow_card_adds_to_suite_and_kb(monkeypatch):
    from oapw.knowledge import learned
    added = []
    monkeypatch.setattr(learned, "add_learned", lambda card: added.append(card.payload["title"]) or "added learned:x")
    case = {"title": "Create a job", "type": "functional", "steps": ["Open /jobs"], "criteria": ["Job created is visible"]}
    q = approvals.ask("recorded_flow", "recorder", "Create a job", "b",
                      ["Add to the regression suite", "Add to the suite and the knowledge base", "Discard"],
                      payload={"case": case, "kb_text": "How to", "env": "qa"})
    approvals.answer(q, 2)
    out = approvals.apply_answered()[0][1]
    assert "regression suite" in out and added == ["How to: Create a job"]
    assert suite.list_cases()[0].tags == "recorded"


# ── Self-healing ──────────────────────────────────────────────────────────────

def test_healed_steps_replace_the_suite_case_only_when_approved():
    case = suite.add_case({"title": "Pay", "steps": ["Click Pay"], "criteria": ["Paid"]})
    q = approvals.ask("heal_case", "functional", "Update", "b", ["Update the suite case", "Keep as is"],
                      payload={"suite_id": case.id, "steps": ["Click Pay now"], "old_steps": ["Click Pay"]})
    approvals.answer(q, 2)
    approvals.apply_answered()
    assert suite.get(case.id).case["steps"] == ["Click Pay"]
    q = approvals.ask("heal_case", "functional", "Update again", "b", ["Update the suite case", "Keep as is"],
                      payload={"suite_id": case.id, "steps": ["Click Pay now", "Confirm"], "old_steps": ["Click Pay"]})
    approvals.answer(q, 1)
    approvals.apply_answered()
    assert suite.get(case.id).case["steps"] == ["Click Pay now", "Confirm"]
    assert suite.get(case.id).case["criteria"] == ["Paid"]


# ── Test data ─────────────────────────────────────────────────────────────────

def test_test_data_templates_and_teardown_is_queued_after_tests():
    from oapw.team.agents import testdata
    assert testdata.render("/c/{{id}}?tag={{run}}&x={{nope}}", {"id": "7", "run": "qa-T1"}) == "/c/7?tag=qa-T1&x={{nope}}"
    assert testdata.pick({"data": {"items": [{"id": 5}]}}, "data.items.0.id") == 5
    assert testdata.pick([{"id": 9}], "id") == 9

    task = board.create_task("T", "qa")
    setup = board.add_item(task.id, "test_data", "Create", {"recipes": ["cust"], "phase": "setup"})
    test = board.add_item(task.id, "functional", "TC1", {"case": {"title": "x"}}, [setup.id])
    board.move(setup.id, "done", "t", "ok", verdict="passed", result={"data": {"vars": {"run": "qa-T1-ab", "customer_id": "12"}}})
    assert testdata.setup_vars(task.id)["customer_id"] == "12"
    assert "customer_id = 12" in testdata.describe(testdata.setup_vars(task.id))
    dispatcher._post_task_items()
    assert [i.agent_type for i in board.list_items(task.id)] == ["test_data", "functional"]     # tests still running
    board.move(test.id, "done", "t", "ok", verdict="failed")
    dispatcher._post_task_items()
    teardown = board.list_items(task.id)[-1]
    assert teardown.agent_type == "test_data" and teardown.spec["phase"] == "teardown"
    dispatcher._post_task_items()
    assert sum(i.agent_type == "test_data" for i in board.list_items(task.id)) == 2           # only once


def test_orchestrator_puts_auto_test_data_between_smoke_and_tests():
    from oapw.team import agents as registry
    from oapw.team.agents.orchestrator import Orchestrator
    registry.load_builtin()
    p = projects.current()
    p.test_data = [projects.DataRecipe("cust", auto=True, setup=[projects.DataRequest("POST", "/c")]),
                   projects.DataRecipe("manual", setup=[projects.DataRequest("POST", "/m")])]
    projects.save(p)
    projects.activate("acme")
    ctx = _ctx("orchestrator")
    ctx.item.spec = {"types": ["accessibility"]}
    result = asyncio.run(Orchestrator().run(ctx))
    fu = [(f.agent_type, f.depends_on, f.spec.get("recipes")) for f in result.follow_ups]
    assert fu == [("smoke", [], None), ("test_data", ["@0"], ["cust"]), ("accessibility", ["@1"], None)]
    ctx.item.spec = {"types": ["accessibility"], "data": []}
    assert [f.agent_type for f in asyncio.run(Orchestrator().run(ctx)).follow_ups] == ["smoke", "accessibility"]


def test_recipes_validate_and_round_trip():
    p = projects.current()
    p.test_data = [projects.DataRecipe("a", setup=[projects.DataRequest("YANK", "/x")])]
    with pytest.raises(projects.ProjectError):
        p.validate()
    p.test_data = [projects.DataRecipe("a"), projects.DataRecipe("a")]
    with pytest.raises(projects.ProjectError):
        p.validate()


# ── Cross-user data ───────────────────────────────────────────────────────────

def test_cross_user_judgement_and_owner_rulings():
    from oapw.team.agents import data_access as da
    assert da.pattern("https://api.x/api/jobs/1234/notes?x=1") == "api.x/api/jobs/{id}/notes"
    assert da.has_id("https://api.x/api/jobs/1234") and da.has_id("https://api.x/api/list?customerId=7")
    assert not da.has_id("https://api.x/api/lookups/countries")
    own = {"fp": da.fingerprint('{"secret": 1}')}
    assert da.judge(own, 403, "", None, True)[0] == "passed"
    assert da.judge(own, 200, '{"mine": 2}', None, True)[0] == "passed"
    assert da.judge(own, 200, '{"secret": 1}', False, True)[0] == "failed"
    assert da.judge(own, 200, '{"secret": 1}', None, False)[0] == "failed"
    assert da.judge(own, 200, '{"secret": 1}', True, True)[0] == "unverified"
    assert da.judge(own, 200, '{"secret": 1}', True, True, "shared")[0] == "passed"
    assert da.judge(own, 200, '{"secret": 1}', True, True, "private")[0] == "failed"
    q = approvals.ask("question", "data_access", "Shared?", "b", ["These are shared by design", "These should be private: treat as bugs"],
                      payload={"env": "qa", "patterns": ["api.x/api/jobs/{id}"]})
    approvals.answer(q, 2)
    assert da.owner_rulings("qa") == (set(), {"api.x/api/jobs/{id}"})
    assert da.owner_rulings("uat") == (set(), set())


# ── Recordings ────────────────────────────────────────────────────────────────

def test_recordings_kept_for_failures_and_dropped_for_passes(tmp_path):
    from oapw.team import recordings
    d = tmp_path / "ev"
    (d / "video").mkdir(parents=True)
    (d / "trace.zip").write_bytes(b"zip")
    (d / "video" / "a.webm").write_bytes(b"webm")
    assert set(recordings.files(d)) == {"trace", "video"}
    assert recordings.context_options(d)["record_video_dir"].endswith("video")
    recordings.prune(d, "failed")
    assert set(recordings.files(d)) == {"trace", "video"}
    recordings.prune(d, "passed")
    assert recordings.files(d) == {}
    (projects.home() / "settings.json").write_text(json.dumps({"video": "off", "trace": "always"}))
    assert recordings.context_options(d) == {} and recordings.mode("trace") == "always"


# ── Project bundles ───────────────────────────────────────────────────────────

def test_bundle_round_trip_without_secrets(monkeypatch):
    from oapw.project import bundle
    from oapw.team import lessons
    p = projects.current()
    p.knowledge.connectors = [projects.ConnectorConfig("jira", "jira", settings={"site_url": "https://x", "email": "me@x.com"})]
    p.personas = [projects.Persona("qa-admin", "qa", "admin@acme.test", "admin")]
    projects.save(p)
    projects.activate("acme")
    suite.add_case({"title": "Pay", "steps": ["Click Pay"]})
    lessons.add("verdict", "Totals add up", "passed", note="rounding is fine")
    monkeypatch.setattr(bundle, "_docs", lambda where: [{"id": "learned:1", "text": "# Fact", "metadata": {"source": "learned"}}])
    data = bundle.export(projects.current(), full_kb=False)
    assert bundle.read_manifest(data)["includes"]["learned"] == 1
    import io
    import zipfile
    toml = zipfile.ZipFile(io.BytesIO(data)).read("project.toml").decode()
    assert "me@x.com" not in toml and "admin@acme.test" in toml

    added = []

    class FakeStore:
        async def add_batch(self, docs):
            added.extend(d["id"] for d in docs)
    monkeypatch.setattr("oapw.knowledge.vector_store.get_knowledge_store", lambda: FakeStore())
    with pytest.raises(bundle.BundleError):
        asyncio.run(bundle.import_bundle(data, "acme", lambda m: None))
    slug = asyncio.run(bundle.import_bundle(data, "acme-copy", lambda m: None))
    assert slug == "acme-copy" and projects.current().slug == "acme-copy"
    assert [c.title for c in suite.list_cases()] == ["Pay"] and added == ["learned:1"]
    assert bundle.is_quarantined("acme-copy") and lessons.list_all() == []     # lessons held in quarantine
    bundle.confirm_quarantine("acme-copy", bundle.CATEGORIES, lambda m: None)
    assert not bundle.is_quarantined("acme-copy")
    assert lessons.list_all()[0]["note"] == "rounding is fine"
    with pytest.raises(bundle.BundleError):
        bundle.read_manifest(b"not a zip")


def test_service_short_names_come_from_the_project_not_the_code():
    p = projects.current()
    p.environments["qa"].services["admin_web"] = "https://admin.qa.acme.test"
    p.environments["qa"].services["billing_service"] = "https://billing.qa.acme.test"
    p.service_aliases = {"money": "billing_service"}
    projects.save(p)
    projects.activate("acme")
    qa = load_env("qa")
    assert qa.url("web") == qa.web_url == "https://qa.acme.test" and qa.url("api") == "https://api.qa.acme.test"
    assert qa.url("admin") == "https://admin.qa.acme.test"          # <name>_web
    assert qa.url("money") == "https://billing.qa.acme.test"        # the project's own short name
    assert qa.url("unknown") == "" and qa.url("") == ""


# ── Source trust ──────────────────────────────────────────────────────────────

def test_jira_and_code_outrank_wiki_pages_and_old_pages_count_less(monkeypatch):
    from oapw.knowledge import rag

    class Hit:
        def __init__(self, i, src, score, **meta):
            self.id, self.text, self.score = i, f"text {i}", score
            self.metadata = {"source": src, "title": i, **meta}

    class Store:
        async def search(self, q, top_k, where=None):
            return [Hit("wiki", "confluence", 0.80, last_modified="2026-12-01"),
                    Hit("old-wiki", "confluence", 0.79, last_modified="2023-01-01"),
                    Hit("ticket", "jira", 0.74), Hit("code", "code", 0.73), Hit("fact", "learned", 0.70)]
    got = asyncio.run(rag.RAGRetriever(Store()).retrieve("q", top_k=5))
    order = [s.id for s in got]
    assert order.index("ticket") < order.index("wiki") and order.index("code") < order.index("wiki")
    assert order.index("fact") < order.index("wiki") and order[-1] == "old-wiki"
    assert rag.staleness({"last_modified": "2024-12-01"}, dt.date(2026, 12, 16)) == 0.8
    assert rag.staleness({}, dt.date(2026, 12, 16)) == 0.95   # undated is not fully trusted (issue #22)
    text = rag.RAGRetriever(Store()).format_context(got)
    assert "CODE, JIRA > DOCUMENT > CONFLUENCE, SHAREPOINT, WEBPAGE" in text and "last edited 2026-12-01" in text

    p = projects.current()
    p.source_weights = {"confluence": 1.0, "jira": 0.85}                       # the owner can change it
    projects.save(p)
    projects.activate("acme")
    assert [s.id for s in asyncio.run(rag.RAGRetriever(Store()).retrieve("q", top_k=2))][0] == "wiki"
    p.source_weights = {"jira": 5}
    with pytest.raises(projects.ProjectError):
        p.validate()


def test_confluence_search_follows_paging(monkeypatch):
    from oapw.enterprise.atlassian_client import AtlassianClient
    calls = []

    async def fake_get(self, path, params=None):
        # Confluence Cloud ignores `start` and pages with an opaque cursor in _links.next
        assert "start" not in params
        start = int(params.get("cursor") or 0)
        calls.append(start)
        limit, total = params["limit"], 60
        results = [{"id": str(i), "title": f"P{i}"} for i in range(start, min(start + limit, total))]
        nxt = f"/rest/api/content/search?cql=x&limit={limit}&cursor={start + limit}" if start + limit < total else ""
        return {"results": results, "_links": {"next": nxt} if nxt else {}}
    monkeypatch.setattr(AtlassianClient, "_get", fake_get)
    client = AtlassianClient(base_url="https://x.atlassian.net", email="e", api_token="t")
    pages = asyncio.run(client.search_confluence("space = ABC", max_results=0))
    assert len(pages) == 60 and calls == [0, 25, 50]
    assert len({p.id for p in pages}) == 60
    assert len(asyncio.run(client.search_confluence("space = ABC", max_results=30))) == 30

    async def same_page(self, path, params=None):                 # a server that keeps repeating itself
        return {"results": [{"id": "1", "title": "P1"}], "_links": {"next": "/x?cursor=again"}}
    monkeypatch.setattr(AtlassianClient, "_get", same_page)
    assert len(asyncio.run(client.search_confluence("space = ABC", max_results=0))) == 1


def test_embedding_shortens_text_that_is_too_long():
    from oapw.core.ollama_client import OllamaError
    from oapw.knowledge.embeddings import EmbeddingService

    class FakeOllama:
        def __init__(self):
            self.sizes = []

        async def embed(self, text, model=None):
            self.sizes.append(len(text))
            if len(text) > 1000:
                raise OllamaError('Ollama embed failed 500: {"error":"the input length exceeds the context length"}')
            return [0.1, 0.2]

    class NoCache:
        def get_llm(self, key):
            return None

        def set_llm(self, key, value):
            pass

    fake = FakeOllama()
    svc = EmbeddingService(ollama=fake, cache=NoCache())
    assert asyncio.run(svc.embed("x" * 3000)) == [0.1, 0.2]
    assert fake.sizes == [3000, 1500, 750]

    class Down(FakeOllama):
        async def embed(self, text, model=None):
            raise OllamaError("Ollama embed failed 503: unavailable")
    with pytest.raises(OllamaError):                        # other errors are not hidden
        asyncio.run(EmbeddingService(ollama=Down(), cache=NoCache()).embed("x" * 3000))


def test_test_record_lists_designed_cases_even_when_not_run():
    from oapw.team import report
    task = board.create_task("ABC-7 Export invoices", "qa", source="jira", source_ref="ABC-7")
    failed_design = board.add_item(task.id, "test_designer", "Design tests: ABC-7", {})
    board.move(failed_design.id, "failed", "test", "OllamaError: the model sent nothing for 300 s")
    rec = report.test_record(task.id)
    assert rec["cases"] == [] and "No test cases were designed" in rec["design_note"] and "300 s" in rec["design_note"]

    design = board.add_item(task.id, "test_designer", "Design tests: ABC-7 (again)", {})
    cases = [{"id": "TC1", "title": "Export as CSV", "type": "functional", "role": "admin", "steps": ["Open invoices", "Click Export"],
              "criteria": ["A CSV file downloads"]},
             {"id": "TC2", "title": "Export API", "type": "api", "criteria": ["200"], "api": {"method": "GET", "path": "/api/export",
                                                                                         "expected_status": [200]}}]
    board.move(design.id, "done", "test", "2 cases", verdict="passed", result={"summary": "2 cases", "data": {"cases": cases}})
    run = board.add_item(task.id, "functional", "TC1 Export as CSV", {"case": cases[0]})
    ev = EvidenceBundle(run.id, 1, "qa", "functional")
    ref = ev.text("download", "invoices.csv 2 KB")
    ev.record("A CSV file downloads", "passed", [ref], "file arrived")
    ev.save()
    board.move(run.id, "done", "test", "ok", verdict="passed", evidence_dir=str(ev.dir), result={"summary": "1/1 passed"})

    rec = report.test_record(task.id)
    assert rec["story"] == "ABC-7" and rec["design_note"] == ""
    tc1, tc2 = rec["cases"]
    assert tc1["result"] == "passed" and tc1["runs"][0]["checks"][0]["evidence"][0]["ref"] == ref
    assert tc2["result"] == "not run" and tc2["api"]["path"] == "/api/export"
    md = report.test_record_markdown(rec)
    assert "## TC1 Export as CSV — PASSED" in md and "1. Open invoices" in md and "## TC2 Export API — NOT RUN" in md
    folder = report.save_test_record(task.id)
    assert json.loads((folder / "test-record.json").read_text())["cases"][1]["id"] == "TC2"


def test_results_of_an_earlier_attempt_are_marked_outdated_and_do_not_count():
    from oapw.team import report
    task = board.create_task("ABC-9 Consent", "qa", source="jira", source_ref="ABC-9")
    case = {"id": "TC2", "title": "Consent API", "type": "api", "criteria": ["stored clean"],
            "api": {"method": "POST", "path": "/api/consent", "expected_status": [201]}}
    test = board.add_item(task.id, "api", "TC2 Consent API", {"case": case})

    def finish(item_id, verdict, reason, **extra):
        board.claim(item_id, "test")
        return board.move(item_id, "done", "test", reason, verdict=verdict, **extra)

    finish(test.id, "failed", "404")
    old_review = board.add_item(task.id, "reviewer", f"Review {test.id}", {"target": test.id})
    finish(old_review.id, "failed", "likely bug")
    old_bug = board.add_item(task.id, "bug_reporter", "Bug draft", {"target": test.id})
    finish(old_bug.id, "passed", "draft")
    curator = board.add_item(task.id, "curator", "Curate", {})
    finish(curator.id, "passed", "1 bug draft")
    assert board.rollup_task(task.id) == "failed" and board.outdated(board.list_items(task.id)) == {}

    import time
    time.sleep(1.1)                                        # the re-run starts later (timestamps are per second)
    board.move(test.id, "queued", "owner", "run again")
    finish(test.id, "unverified", "TC2: not sent: /api/consent needs a real value for id", result={"summary": "TC2: not sent: needs a real value for id"})
    new_review = board.add_item(task.id, "reviewer", f"Review {test.id}", {"target": test.id})
    finish(new_review.id, "unverified", "confirmed")

    old = board.outdated(board.list_items(task.id))
    assert set(old) == {old_review.id, old_bug.id, curator.id} and test.id in old[old_review.id]
    assert board.rollup_task(task.id) == "done"            # the outdated failed review no longer fails the run
    s = report.task_summary(task.id)
    by_id = {i["id"]: i for i in s["items"]}
    assert by_id[old_review.id]["outdated"] and not by_id[new_review.id]["outdated"]
    rec = report.test_record(task.id, s)
    assert rec["cases"][0]["result"] == "unverified" and rec["cases"][0]["why"].startswith("not sent")
