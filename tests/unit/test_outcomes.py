"""R5 — truthful run outcomes: what the testing concluded, apart from how the plumbing ended.

The derivation is pure (derive_outcome takes the same plain dicts as flow.build_flow),
so the classification rules are pinned without a database — including the two the
historical data forces: a recorded failure concludes the outcome even when stale
items still sit in live stages (T19), and the environment smoke check never counts
as a test result (T40/T67). The store tests then pin provenance: a manual outcome
is never overwritten by derivation or backfill, closure through the board stores a
derived outcome, and the backfill is idempotent and skips manual rows.
"""

from __future__ import annotations

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import board, llm, outcomes


def item(agent, stage="done", verdict="", **kw):
    base = {"id": kw.pop("id", "W1"), "agent": agent, "stage": stage, "verdict": verdict,
            "outdated": ""}
    base.update(kw)
    return base


def case(cid, result, runs=None):
    return {"id": cid, "result": result, "runs": runs or []}


def other(agent, stage="done", verdict=""):
    return {"item": "W9", "agent": agent, "stage": stage, "verdict": verdict}


def record(cases=None, others=None):
    return {"cases": cases or [], "other_checks": others or []}


def task(**kw):
    base = {"id": "T1", "title": "XX-1", "source_ref": "XX-1", "plan": {}}
    base.update(kw)
    return base


def derive(items=None, rec=None, **tkw):
    return outcomes.derive_outcome(task(**tkw), items or [], rec or record())


# ── The classification ────────────────────────────────────────────────────────

def test_all_passed_and_complete_is_pass():
    out = derive(rec=record(cases=[case("TC1", "passed"), case("TC2", "passed")]))
    assert out["outcome"] == "pass" and out["counts"]["passed"] == 2


def test_a_failure_is_a_fail_even_with_stale_live_items():
    """T19's shape: 33 recorded failures, a few items still sitting in live stages."""
    out = derive(rec=record(cases=[case("TC1", "failed"), case("TC2", "passed"),
                                   case("TC3", "running"), case("TC4", "unverified")]))
    assert out["outcome"] == "fail"
    assert out["counts"]["still_open"] == 1


def test_closure_ends_the_run_even_with_live_items():
    plan = {"closure": {"closed_at": "2026-12-19T07:44:49", "tally": "2 passed"}}
    out = derive(rec=record(cases=[case("TC1", "passed"), case("TC2", "running")]), plan=plan)
    assert out["outcome"] == "partial"      # one case never finished; nothing failed


def test_t10_shape_closure_with_a_failure_is_fail():
    plan = {"closure": {"closed_at": "2026-12-19T07:44:49",
                        "tally": "17 passed, TC8 failed, TC17/TC19 unverified"}}
    out = derive(rec=record(cases=[case("TC1", "passed"), case("TC8", "failed"),
                                   case("TC17", "unverified")]), plan=plan)
    assert out["outcome"] == "fail"
    assert "closure recorded 2026-12-19" in out["basis"]


def test_passes_and_unverified_complete_is_partial():
    out = derive(rec=record(cases=[case("TC1", "passed"), case("TC2", "unverified")]))
    assert out["outcome"] == "partial"


def test_passes_with_cases_never_run_is_partial_not_pass():
    out = derive(rec=record(cases=[case("TC1", "passed"), case("TC2", "not run")]))
    assert out["outcome"] == "partial"


def test_only_unverified_is_unverified():
    """T65's shape: the registrations completed, both recorded checks unverified."""
    out = derive(rec=record(cases=[case("TC1", "unverified"), case("TC2", "unverified")]))
    assert out["outcome"] == "unverified" and out["counts"]["unverified"] == 2


def test_checks_finished_without_any_verdict_is_unverified():
    """T1's shape: checks ran (and blocked) but produced no verdict at all."""
    out = derive(rec=record(others=[other("exploratory", "blocked", "")]))
    assert out["outcome"] == "unverified" and out["counts"]["finished_checks"] == 1


def test_live_testing_work_without_results_is_in_progress():
    out = derive(rec=record(cases=[case("TC1", "running")]))
    assert out["outcome"] == "in_progress"


def test_design_only_and_empty_records_are_not_recorded():
    assert derive(rec=record(cases=[case("TC1", "not run")]))["outcome"] == "not_recorded"
    assert derive()["outcome"] == "not_recorded"


def test_smoke_never_counts_as_a_test_result():
    """T40 (a crashed smoke check) and T67 (a smoke check still 'running'):
    an environment check is not a testing outcome."""
    crashed = derive(rec=record(others=[other("smoke", "failed", "")]))
    assert crashed["outcome"] == "not_recorded" and crashed["counts"]["finished_checks"] == 0
    running = derive(items=[item("smoke", "running")], rec=record(others=[other("smoke", "running", "")]))
    assert running["outcome"] == "not_recorded" and running["counts"]["live"] == 0


def test_other_item_types_count_not_just_functional_and_api():
    """F7: an accessibility failure and a security pass are test results too."""
    out = derive(rec=record(others=[other("accessibility", "done", "failed"),
                                    other("security", "done", "passed")]))
    assert out["outcome"] == "fail"
    assert out["counts"]["failed"] == 1 and out["counts"]["passed"] == 1


def test_orphan_case_work_counts_and_outdated_orphans_do_not():
    """Externally driven runs record case work that never joined a designed case."""
    live_items = [item("functional", "done", "failed", id="W7")]
    out = derive(items=live_items, rec=record())
    assert out["outcome"] == "fail" and out["counts"]["failed"] == 1
    stale = [item("functional", "done", "failed", id="W7", outdated="W8 was run again afterwards")]
    assert derive(items=stale, rec=record())["outcome"] == "not_recorded"
    joined = [item("functional", "done", "failed", id="W7")]
    rec = record(cases=[case("TC1", "passed", runs=[{"item": "W7"}])])
    out = derive(items=joined, rec=rec)
    assert out["counts"]["failed"] == 0 and out["outcome"] == "pass"   # counted once, via the case


def test_t68_shape_partial_record_derives_unverified_not_the_external_pass():
    """ABC-4802's in-app record: one unverified check finished, one blocked with
    no verdict, a queued smoke check. The story's real PASS lives outside the
    app — the derivation must not invent it (the owner sets it by hand)."""
    rec = record(others=[other("exploratory", "done", "unverified"),
                         other("exploratory", "blocked", ""),
                         other("smoke", "queued", "")])
    out = derive(rec=rec)
    assert out["outcome"] == "unverified"
    assert out["counts"]["unverified"] == 1 and out["counts"]["live"] == 0


# ── The store: provenance, closure write-in, manual control ──────────────────

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    reset_config()
    llm.reset()
    p = projects.create("acme", "Acme")
    projects.save(p)
    projects.activate("acme")
    yield tmp_path


def _run_with_item(agent="functional", verdict="passed"):
    t = board.create_task("XX-1", "qa", source="jira", source_ref="XX-1")
    it = board.add_item(t.id, agent, "did the check")
    board.move(it.id, "done", "tester", "ran", verdict=verdict)
    return t


def test_rollup_at_closure_stores_a_derived_outcome(home):
    t = _run_with_item(verdict="passed")
    assert board.rollup_task(t.id) == "done"
    view = outcomes.stored_outcome(t.id)
    assert view is not None and view["outcome"] == "pass" and view["provenance"] == "derived"
    t2 = _run_with_item(verdict="failed")
    assert board.rollup_task(t2.id) == "failed"
    view2 = outcomes.stored_outcome(t2.id)
    assert view2["outcome"] == "fail" and view2["provenance"] == "derived"


def test_manual_outcome_is_never_overwritten(home):
    t = _run_with_item(verdict="passed")
    board.rollup_task(t.id)
    view = outcomes.set_manual(t.id, "partial")
    assert view["provenance"] == "manual" and view["outcome"] == "partial"
    assert outcomes.refresh_derived(t.id)["outcome"] == "partial"     # closure path respects it
    assert outcomes.stored_outcome(t.id)["provenance"] == "manual"
    back = outcomes.clear_manual(t.id)
    assert back["provenance"] == "derived" and back["outcome"] == "pass"   # live derivation again
    assert outcomes.stored_outcome(t.id) is None


def test_set_manual_validates(home):
    t = _run_with_item()
    with pytest.raises(ValueError):
        outcomes.set_manual(t.id, "green-ish")
    with pytest.raises(KeyError):
        outcomes.set_manual("T999", "pass")


# ── The backfill ──────────────────────────────────────────────────────────────

def test_backfill_stores_skips_manual_and_is_idempotent(home):
    a = _run_with_item(agent="exploratory", verdict="failed")     # a failure in the record
    b = _run_with_item(agent="functional", verdict="passed")      # a pass (orphan case work)
    c = board.create_task("XX-9", "qa", source="jira", source_ref="XX-9")   # no record at all
    outcomes.set_manual(b.id, "unverified")                       # the owner's word on B

    first = {e["task_id"]: e for e in outcomes.backfill()}
    # (A and B already carry derived rows — finishing their items rolled the
    # tasks up — so the backfill restates them with backfill provenance; C,
    # which never ran anything, is stored fresh.)
    assert first[a.id]["outcome"] == "fail" and first[a.id]["action"] == "updated"
    assert first[b.id]["action"].startswith("skipped")            # manual untouched
    assert first[c.id]["outcome"] == "not_recorded" and first[c.id]["action"] == "stored"
    assert outcomes.stored_outcome(a.id)["provenance"] == "backfill"
    assert outcomes.stored_outcome(b.id)["provenance"] == "manual"

    second = {e["task_id"]: e for e in outcomes.backfill()}
    assert second[a.id]["action"] == "unchanged"                  # idempotent
    assert second[c.id]["action"] == "unchanged"
    assert second[b.id]["action"].startswith("skipped")
    rows = outcomes.stored_map()
    assert rows[a.id]["outcome"] == "fail" and rows[c.id]["outcome"] == "not_recorded"


# ── Endpoints ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from oapw.web import app as web_app
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setattr(projects, "has_persona_secret", lambda slug, p: False)
    monkeypatch.setattr(web_app, "_credential_status", lambda p: {"atlassian": False, "bitbucket": False})
    reset_config()
    llm.reset()
    app = web_app.create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False,
                             manage_system=False, auth=False)
    c = TestClient(app)
    c.headers["X-OAPW-Token"] = app.state.token
    assert c.post("/api/projects", json={"slug": "acme", "name": "Acme"}).status_code == 200
    yield c


def test_outcome_endpoints(client):
    t = _run_with_item(verdict="passed")
    board.rollup_task(t.id)
    rows = client.get("/api/tasks").json()
    row = next(r for r in rows if r["id"] == t.id)
    assert row["outcome"]["outcome"] == "pass" and row["passed"] == 1     # F7: all-type counts
    detail = client.get(f"/api/tasks/{t.id}").json()
    assert detail["outcome"]["outcome"] == "pass" and detail["outcome"]["stored"] is True
    assert {o["key"] for o in detail["outcome_options"]} == set(outcomes.OUTCOME_KEYS)

    saved = client.post(f"/api/tasks/{t.id}/outcome", json={"outcome": "partial"})
    assert saved.status_code == 200 and saved.json()["provenance"] == "manual"
    assert client.get(f"/api/tasks/{t.id}").json()["outcome"]["outcome"] == "partial"
    assert client.post(f"/api/tasks/{t.id}/outcome", json={"outcome": "nope"}).status_code == 400
    assert client.post("/api/tasks/T999/outcome", json={"outcome": "pass"}).status_code == 404
    cleared = client.post(f"/api/tasks/{t.id}/outcome", json={"outcome": ""})
    assert cleared.status_code == 200 and cleared.json()["outcome"] == "pass"
    assert outcomes.stored_outcome(t.id) is None
