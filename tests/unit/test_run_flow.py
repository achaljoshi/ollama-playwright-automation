"""R1 — the run-flow stepper: seven plain-language stages derived from a run's own records.

The derivations are pure (build_flow takes plain dicts), so these tests pin the honest-state
rules without a database: a stage the app has no record of must say "not recorded", never a
guessed state — including for externally driven (Muse-hosted) runs whose design lives in a
design file and whose approval card may carry no task link.
"""

from __future__ import annotations

import json

from oapw.team import flow


def item(agent, stage="done", verdict="", **kw):
    base = {"id": kw.pop("id", "W1"), "agent": agent, "stage": stage, "verdict": verdict,
            "summary": "", "reason": "", "criteria": [], "outdated": "", "case": None}
    base.update(kw)
    return base


def case(cid, result, runs=None):
    return {"id": cid, "result": result, "runs": runs or []}


def record(cases=None, others=None, note=""):
    return {"cases": cases or [], "other_checks": others or [], "design_note": note}


def task(**kw):
    base = {"id": "T1", "title": "XX-1", "source_ref": "XX-1", "plan": {}}
    base.update(kw)
    return base


def stages(out):
    return {s["key"]: s for s in out["stages"]}


def test_stage_order_is_the_story_journey():
    out = flow.build_flow(task(), [], [], record(), None, [])
    assert [s["key"] for s in out["stages"]] == ["readiness", "design", "approval", "execution",
                                                 "evidence_review", "verdict", "defects"]


def test_empty_run_says_not_recorded_not_invented():
    st = stages(flow.build_flow(task(), [], [], record(), None, []))
    assert st["readiness"]["state"] == "not_recorded"
    assert st["design"]["state"] == "not_recorded"
    assert st["approval"]["state"] == "not_started"
    assert st["execution"]["state"] == "not_recorded"
    assert st["evidence_review"]["state"] == "not_recorded"
    assert st["verdict"]["state"] == "not_started"
    assert st["defects"]["state"] == "not_recorded"


def test_closed_story_run_with_held_bug_draft():
    """T10/ABC-5185 shape: design file, closure tally in the plan, one held bug draft."""
    design = {"cases": 20, "saved": "2026-12-18", "readiness": "", "open_questions": 7}
    items = [item("functional", verdict="passed"), item("reviewer", verdict="passed"),
             item("reviewer", verdict="failed")]
    items[0]["criteria"] = [{"evidence": ["a.png", "b.png"]}]
    cards = [{"id": "Q4", "kind": "bug_draft", "title": "[qa] a bug", "status": "open",
              "options": ["File it", "Hold"], "answer": 0}]
    rec = record(cases=[case(f"TC{n}", r) for n, r in
                        enumerate(["passed"] * 14 + ["failed"] + ["unverified"] * 5, 1)])
    closed = task(plan={"closure": {"closed_at": "2026-12-19T07:44:49",
                                    "tally": "17 passed, TC8 failed, TC17/TC19 unverified"}})
    st = stages(flow.build_flow(closed, items, cards, rec, design, []))
    assert st["readiness"]["state"] == "not_recorded"          # readiness happened in chat, not the app
    assert st["design"]["state"] == "done" and st["design"]["counts"]["cases"] == 20
    assert st["approval"]["state"] == "not_recorded"           # no card: settled outside the page
    assert st["execution"]["state"] == "done"
    assert "14 passed · 1 failed · 5 unverified" in st["execution"]["summary"]
    assert st["evidence_review"]["state"] == "done"
    assert st["evidence_review"]["counts"]["evidence_files"] == 2
    assert st["verdict"]["state"] == "done"
    assert "17 passed, TC8 failed" in st["verdict"]["summary"]
    assert st["defects"]["state"] == "waiting" and st["defects"]["counts"]["waiting"] == 1


def test_design_file_with_readiness_and_open_design_card():
    """T68/ABC-4802 shape: design saved after the fact, its approval card still open, no cases ran in-app."""
    design = {"cases": 6, "saved": "2026-12-22", "readiness": "ready with questions", "open_questions": 1}
    cards = [{"id": "Q24", "kind": "question", "title": "Review test design for ABC-4802", "status": "open",
              "options": ["Approve", "Changes"], "answer": 0}]
    items = [item("exploratory", verdict="unverified"), item("reviewer", verdict="unverified"),
             item("smoke", stage="queued")]
    others = [{"item": "W1", "agent": "exploratory", "stage": "done", "verdict": "unverified"},
              {"item": "W2", "agent": "smoke", "stage": "queued", "verdict": ""}]
    st = stages(flow.build_flow(task(source_ref="ABC-4802"), items, cards, record(others=others), design, []))
    assert st["readiness"]["state"] == "done"
    assert "ready with questions" in st["readiness"]["summary"]
    assert st["design"]["counts"]["cases"] == 6
    assert st["approval"]["state"] == "waiting"
    assert st["execution"]["state"] == "in_progress"
    assert st["verdict"]["state"] == "in_progress"             # the PASS lives outside the app; not claimed
    assert st["defects"]["state"] == "not_recorded"            # QAS-3 was filed outside the app; not claimed


def test_regression_leftovers_stay_in_progress_with_counts():
    """T19 shape: most cases have results, some still sit open in the app, reviews partly uncompleted."""
    cases = [case(f"TC{n}", r) for n, r in enumerate(["passed"] * 9 + ["failed"] * 33
                                                      + ["unverified"] * 53 + ["running"] * 2, 1)]
    items = [item("reviewer", verdict="passed"), item("reviewer", stage="blocked", verdict="")]
    st = stages(flow.build_flow(task(source_ref="WP-REGRESSION"), items, [], record(cases=cases), None, []))
    assert st["execution"]["state"] == "in_progress"
    assert "95 of 97 cases finished" in st["execution"]["summary"]
    assert st["evidence_review"]["state"] == "blocked"
    assert st["verdict"]["state"] == "in_progress"
    assert st["design"]["state"] == "done"                     # cases exist in the record


def test_no_reviewer_no_cards_run():
    """T65 shape: work finished in the app, but no reviews and no cards were ever recorded."""
    items = [item("functional", verdict=""), item("functional", verdict="")]
    rec = record(cases=[case("P1", "unverified"), case("P2", "unverified")],
                 others=[{"item": "W9", "agent": "smoke", "stage": "blocked", "verdict": ""}])
    design = {"cases": 2, "saved": "2026-12-21", "readiness": "", "open_questions": 0}
    st = stages(flow.build_flow(task(source_ref="NIGHTLY-PENDING-20260101"), items, [], rec, design, []))
    assert st["evidence_review"]["state"] == "not_recorded"
    assert st["defects"]["state"] == "not_recorded"
    assert st["approval"]["state"] == "not_recorded"
    assert st["execution"]["counts"]["cases_finished"] == 2


def test_answered_design_card_and_filed_bug():
    cards = [{"id": "Q1", "kind": "question", "title": "Review test design for XX-1", "status": "answered",
              "options": ["Approve the design", "Ask for changes"], "answer": 1},
             {"id": "Q2", "kind": "bug_draft", "title": "a bug", "status": "answered",
              "options": ["File it", "Hold"], "answer": 1}]
    filed = [{"key": "QAS-9", "filed_at": "2026-12-22"}]
    design = {"cases": 3, "saved": "2026-12-22", "readiness": "", "open_questions": 0}
    st = stages(flow.build_flow(task(), [], cards, record(), design, filed))
    assert st["approval"]["state"] == "done"
    assert "Approve the design" in st["approval"]["summary"]
    assert st["defects"]["state"] == "done" and "QAS-9" in st["defects"]["summary"]


def test_designer_items_without_design_file():
    items = [item("test_designer", stage="done")]
    rec = record(cases=[case("TC1", "passed")])
    st = stages(flow.build_flow(task(), items, [], rec, None, []))
    assert st["design"]["state"] == "done"
    assert st["approval"]["state"] == "not_recorded"


def test_load_design_matches_story_field_and_skips_sources(tmp_path):
    (tmp_path / "ABC-1-20260101-010101.json").write_text(json.dumps(
        {"story": "ABC-1", "cases": [1, 2], "saved": "20260101-010101",
         "summary": "Checks. Readiness: ready. More.", "open_questions": []}))
    (tmp_path / "ABC-1-20260202-020202.json").write_text(json.dumps(
        {"story": "ABC-1", "cases": [1, 2, 3], "saved": "20260202-020202",
         "summary": "Newer.", "open_questions": [{"q": "x"}]}))
    (tmp_path / "ABC-1.sources.json").write_text(json.dumps({"story": "ABC-1", "cases": [9]}))
    (tmp_path / "ABC-2-20260101-010101.json").write_text(json.dumps({"story": "ABC-2", "cases": [1]}))
    got = flow.load_design("ABC-1", tmp_path)
    assert got is not None and got["cases"] == 3 and got["saved"] == "2026-02-02"
    assert flow._fmt_saved("20261220") == "2026-12-20"
    assert flow._fmt_saved("2026-12-21") == "2026-12-21"
    assert got["open_questions"] == 1
    assert flow.load_design("ABC-9", tmp_path) is None
    assert flow.load_design("", tmp_path) is None


def test_run_flow_end_to_end_with_unlinked_design_card():
    """Through the real board: an unlinked 'review the design' card for the story is picked up."""
    from oapw.team import approvals, board
    t = board.create_task("ABC-9999 design review run", "qa", source="jira", source_ref="ABC-9999")
    it = board.add_item(t.id, "functional", "TC1 something", {"case": {"id": "TC1", "title": "something"}})
    board.claim(it.id, "tester")
    board.move(it.id, "done", "tester", "ran", verdict="passed")
    approvals.ask("question", "designer", "Review test design for ABC-9999", "6 cases.",
                  ["Approve", "Changes"], task_id="")
    out = flow.run_flow(t.id)
    st = stages(out)
    assert st["approval"]["state"] == "waiting"
    assert st["execution"]["counts"]["passed"] == 1
    assert out["story"] == "ABC-9999"
