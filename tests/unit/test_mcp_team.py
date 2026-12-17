"""Claude Code's QA subagents working through the app: runs, review verdicts, bugs, stale sessions."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace as NS

import pytest
from oapw import mcp_team as t
from oapw.core.config import reset_config
from oapw.mcp_server import ToolError
from oapw.team import board, report
from oapw.team.evidence import EvidenceBundle

QA_WEB = "https://app.qa.acme-portal.test"


@pytest.fixture(autouse=True)
def team_home(tmp_path, monkeypatch):
    from oapw.team import envs
    monkeypatch.setattr(envs, "_load_dotenv", lambda: None)
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "acme-portal.com")
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", QA_WEB)
    monkeypatch.setattr(t, "kick", lambda: None)
    reset_config()
    yield tmp_path


def _tested_item(task, criteria):
    it = board.add_item(task.id, "functional", "TC1 Notes limit", {"case": {"title": "Notes limit"}, "external": t.EXTERNAL})
    board.claim(it.id, t.ACTOR)
    it = board.get_item(it.id)
    bundle = EvidenceBundle(it.id, it.attempts, task.env, "functional")
    ref = bundle.text("after_steps", "Saved. Notes are too long")
    for name, verdict in criteria:
        bundle.record(name, verdict, [ref], "seen on the page", method="llm")
    bundle.save()
    board.move(it.id, "review", t.ACTOR, "waiting", verdict=bundle.overall, evidence_dir=str(bundle.dir))
    return board.get_item(it.id)


async def test_review_overrides_the_tester_and_shows_on_the_run_page():
    task = board.create_task("ABC-1", "qa", source="jira", source_ref="ABC-1")
    it = _tested_item(task, [("Notes save at 4000 characters", "passed"), ("Too long shows an error", "passed")])
    with pytest.raises(ToolError, match="not a criterion"):
        await t.review_save(task.id, it.id, [{"criterion": "something else", "verdict": "passed", "explanation": "x"}])
    with pytest.raises(ToolError, match="missing"):
        await t.review_save(task.id, it.id, [{"criterion": "Notes save at 4000 characters", "verdict": "passed",
                                              "explanation": "x"}])
    out = await t.review_save(task.id, it.id, [
        {"criterion": "Notes save at 4000 characters", "verdict": "passed", "classification": "none", "explanation": "saved"},
        {"criterion": "Too long shows an error", "verdict": "failed", "classification": "real_bug",
         "explanation": "the page says Saved"}])
    assert "final verdict failed" in out and "Likely bugs" in out
    assert board.get_item(it.id).stage == "done" and board.get_item(it.id).verdict == "failed"
    item = next(i for i in report.task_summary(task.id)["items"] if i["id"] == it.id)
    by = {c["criterion"]: c for c in item["criteria"]}
    assert by["Too long shows an error"]["verdict"] == "failed" and by["Too long shows an error"]["tester_verdict"] == "passed"
    assert by["Too long shows an error"]["classification"] == "real_bug"


async def test_run_start_plans_smoke_and_only_app_checks(monkeypatch, tmp_path):
    monkeypatch.setattr("oapw.mcp_server._environment", lambda name="": NS(name="qa"))
    monkeypatch.setattr("oapw.mcp_server._folder", lambda: tmp_path)
    (tmp_path / "ABC-1-20260101-000000.json").write_text(json.dumps({"saved": "x", "cases": [
        {"id": "TC1", "priority": "high", "type": "functional", "title": "Notes limit"}]}))
    with pytest.raises(ToolError, match="Not an app check"):
        await t.run_start("ABC-1", checks=["functional"])
    out = await t.run_start("abc-1")
    run = out.split()[1]
    assert [i.agent_type for i in board.list_items(run)] == ["smoke"] and "TC1 [high, functional] Notes limit" in out
    out = await t.run_start("ABC-1", checks=["accessibility", "security"])
    run = out.split()[1]
    (orch,) = board.list_items(run)
    assert orch.agent_type == "orchestrator" and orch.spec["types"] == ["accessibility", "security"]
    status = await t.run_status(run)
    assert "orchestrator" in status and "queued" in status


async def test_bug_draft_carries_evidence_and_duplicates(monkeypatch):
    task = board.create_task("ABC-1", "qa", source="jira", source_ref="ABC-1")
    it = _tested_item(task, [("Too long shows an error", "failed")])
    shots = __import__("pathlib").Path(it.evidence_dir) / "shots"
    shots.mkdir()
    (shots / "01_error.png").write_bytes(b"png")

    async def similar(ctx, summary, detail):
        return [{"key": "ABC-9", "summary": "Notes length", "status": "Open", "score": 0.9}]
    monkeypatch.setattr("oapw.team.duplicates.find", similar)
    cards = []
    monkeypatch.setattr("oapw.team.approvals.ask", lambda *a, **k: cards.append((a, k)) or "Q7")
    out = await t.bug_draft(task.id, it.id, "Too-long notes are saved", ["Open notes", "Type 4001 characters", "Save"],
                            "An error 'Notes are too long'", "The page says Saved", criterion="Too long shows an error")
    assert "Q7" in out and "ABC-9" in out
    (args, kwargs), = cards
    assert args[0] == "bug_draft" and args[4][1].startswith("Add to ABC-9") and kwargs["rec"] == 2
    assert kwargs["payload"]["files"][0].endswith("01_error.png") and kwargs["payload"]["duplicates"] == ["ABC-9"]
    assert "1. Open notes" in kwargs["payload"]["description"] and kwargs["payload"]["summary"] == "[qa] Too-long notes are saved"


def test_claude_sessions_are_never_rerun_by_the_app():
    from oapw.team import dispatcher
    task = board.create_task("ABC-1", "qa")
    ext = board.add_item(task.id, "functional", "external", {"external": t.EXTERNAL})
    old = board.add_item(task.id, "functional", "external, abandoned", {"external": t.EXTERNAL})
    own = board.add_item(task.id, "functional", "app's own", {})
    for it in (ext, old, own):
        board.claim(it.id, "x")
    long_ago = (dt.datetime.now() - dt.timedelta(hours=5)).isoformat(timespec="seconds")
    from oapw.team.store import connect
    with connect() as conn:
        conn.execute("UPDATE work_items SET started_at=? WHERE id IN (?, ?)", (long_ago, old.id, own.id))
        conn.execute("UPDATE work_items SET started_at=? WHERE id=?",
                     ((dt.datetime.now() - dt.timedelta(hours=1)).isoformat(timespec="seconds"), ext.id))
    dispatcher._recover_stale()
    assert board.get_item(ext.id).stage == "running"
    assert board.get_item(old.id).stage == "blocked"
    assert board.get_item(own.id).stage == "queued"


class _Page:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append((name, a, k))
            return self
        return f


def test_targets_map_to_playwright_locators():
    page = _Page()
    t._locator(page, "role=button name=Save")
    t._locator(page, "label=Email")
    t._locator(page, "css=.x > a")
    t._locator(page, "#submit")
    t._locator(page, "Save changes")
    names = [c[0] for c in page.calls]
    assert names[:4] == ["get_by_role", "get_by_label", "locator", "locator"]
    assert page.calls[0][2] == {"name": "Save"} and page.calls[2][1] == (".x > a",)
    assert "or_" in names[4:]


async def test_review_save_refuses_a_review_that_contradicts_deterministic_evidence():
    task = board.create_task("ABC-2", "qa", source="jira", source_ref="ABC-2")
    it = board.add_item(task.id, "api", "TC1 status", {"case": {"title": "status"}, "external": t.EXTERNAL})
    board.claim(it.id, t.ACTOR)
    it = board.get_item(it.id)
    bundle = EvidenceBundle(it.id, it.attempts, task.env, "api")
    ref = bundle.http("GET", "https://api.qa.acme-portal.test/notes", 500, None, "boom")
    bundle.record("notes return 200", "failed", [ref], "got 500", method="deterministic",
                  expected="200", actual="500")
    bundle.save()
    board.move(it.id, "review", t.ACTOR, "waiting", verdict="failed", evidence_dir=str(bundle.dir))
    with pytest.raises(ToolError, match="evidence gate"):
        await t.review_save(task.id, it.id, [{"criterion": "notes return 200", "verdict": "passed",
                                              "classification": "none", "explanation": "looks fine to me"}])
    assert board.get_item(it.id).stage == "review"      # not finalised
    out = await t.review_save(task.id, it.id, [{"criterion": "notes return 200", "verdict": "failed",
                                                "classification": "real_bug", "explanation": "500 confirmed"}])
    assert "final verdict failed" in out
    assert board.get_item(it.id).stage == "done" and board.get_item(it.id).verdict == "failed"
