"""R2 — the Dashboard's outcome panels: decisions grouped by story, per-story verdicts
from the R1 flow (never the task status), the defect summary, and KB/sync health.

The builders are pure (cards/tasks/status dicts in, panel data out), so these tests pin
the honest-labelling rules without a database: verdicts say "not recorded" when the flow
has none, defects filed outside the app are not invented, and the chunk count comes from
the Chroma sqlite file — never from a cold load of the whole index (audit F1/F2/F12).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from oapw.team import dashboard
from oapw.web import system

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)


def card(cid, kind, title, task_id="", body="", status="open", asked_at="2026-12-20T10:00:00"):
    return SimpleNamespace(id=cid, kind=kind, title=title, body=body, task_id=task_id,
                           status=status, asked_at=asked_at)


def task(tid, ref, created="2026-12-20T10:00:00", title=None, status="failed"):
    return SimpleNamespace(id=tid, source_ref=ref, title=title if title is not None else ref,
                           env="qa", status=status, created_at=created)


# ── Decisions ─────────────────────────────────────────────────────────────────

def test_decisions_group_open_cards_by_story_from_title_then_task():
    cards = [
        card("Q24", "question", "Review test design for ABC-4802", asked_at="2026-12-22T13:33:34"),
        card("Q4", "bug_draft", "[qa] Customer Portal completes acceptance", task_id="T10",
             asked_at="2026-12-18T14:24:45"),
        card("Q5", "kb_proposal", "Verified behaviour on qa: ABC-5185", task_id="T10"),
        card("Q9", "bug_draft", "[qa] Partial progress lost", task_id="T11", body="Seen on ABC-5187 overnight"),
        card("Q1", "question", "Already answered", status="answered"),
    ]
    tasks = [task("T10", "ABC-5185"), task("T11", "ABC-5187")]
    out = dashboard.build_decisions(cards, tasks, now=NOW)
    assert out["total"] == 4                       # the answered card is not waiting
    groups = {g["story"]: g for g in out["groups"]}
    assert set(groups) == {"ABC-4802", "ABC-5185", "ABC-5187"}
    assert groups["ABC-5185"]["count"] == 2          # Q4 via its task, Q5 via its title
    assert groups["ABC-5187"]["count"] == 1          # Q9 via the story key in its body
    assert groups["ABC-4802"]["cards"][0]["kind_label"] == "Decision"
    assert groups["ABC-5185"]["oldest_days"] == 4
    kinds = {k["kind"]: k["count"] for k in out["by_kind"]}
    assert kinds == {"question": 1, "bug_draft": 2, "kb_proposal": 1}


def test_decisions_unmatched_card_lands_in_other_not_invented_story():
    out = dashboard.build_decisions([card("Q3", "promote_script", "Add 1 passing case(s)?")], [], now=NOW)
    assert out["groups"][0]["story"] == "Other"
    # An NIGHTLY-PENDING-20260101-style ref must not be misread as a Jira key.
    out = dashboard.build_decisions(
        [card("Q23", "promote_script", "Add cases", task_id="T50",
              body="run NIGHTLY-PENDING-20260101 finished")],
        [task("T50", "NIGHTLY-PENDING-20260101")], now=NOW)
    assert out["groups"][0]["story"] == "NIGHTLY-PENDING-20260101"


def test_decisions_cards_own_run_story_beats_a_story_merely_mentioned():
    # Q12's shape: a ABC-5187 card whose body references the ABC-3991 step-order story.
    cards = [card("Q12", "kb_proposal", "Spanish: same order, one step per form",
                  task_id="T11", body="Step order follows ABC-3991")]
    out = dashboard.build_decisions(cards, [task("T11", "ABC-5187")], now=NOW)
    assert out["groups"][0]["story"] == "ABC-5187"


# ── Latest outcomes ───────────────────────────────────────────────────────────

def _flow_of(verdicts):
    def flow_of(task_id):
        state, summary, counts = verdicts[task_id]
        return {"stages": [{"key": "verdict", "state": state, "summary": summary, "counts": counts}]}
    return flow_of


def test_outcomes_take_the_newest_run_per_story_and_its_flow_verdict():
    tasks = [task("T9", "ABC-5185", created="2026-12-18T10:00:00"),
             task("T10", "ABC-5185", created="2026-12-19T10:00:00"),
             task("T19", "WP-REGRESSION", created="2026-12-20T10:00:00")]
    verdicts = {"T10": ("done", "Run closed — 17 passed.", {"passed": 17, "failed": 1, "unverified": 2}),
                "T19": ("in_progress", "Results so far — no final verdict is recorded yet.",
                        {"passed": 9, "failed": 33, "unverified": 53})}
    rows = dashboard.build_outcomes(tasks, _flow_of(verdicts))
    assert [r["task_id"] for r in rows] == ["T19", "T10"]      # newest story first, T9 superseded
    assert rows[1]["verdict_state"] == "done" and rows[1]["passed"] == 17
    assert rows[0]["verdict_state"] == "in_progress"           # the flow's words, not status "open"


def test_outcomes_flow_failure_reads_as_not_recorded_never_as_status():
    def boom(task_id):
        raise RuntimeError("no record")
    rows = dashboard.build_outcomes([task("T1", "ABC-1", status="failed")], boom)
    assert rows[0]["verdict_state"] == "not_recorded"
    assert "No verdict could be read" in rows[0]["verdict_summary"]


# ── Defect summary ────────────────────────────────────────────────────────────

def test_defect_summary_counts_drafts_and_filed_ledger():
    cards = [card("Q4", "bug_draft", "[qa] Defect one", task_id="T10"),
             card("Q9", "bug_draft", "[qa] Defect two", task_id="T10"),
             card("Q8", "bug_draft", "[qa] Resolved as designed", task_id="T10", status="applied"),
             card("Q2", "kb_proposal", "Not a defect", task_id="T10")]
    filed = [{"key": "QAS-9", "task_id": "T10", "filed_at": "2026-12-22T10:00:00"}]
    out = dashboard.build_defect_summary(cards, [task("T10", "ABC-5185")], filed)
    assert out["waiting"] == 2 and out["decided"] == 1
    assert out["filed_count"] == 1 and out["filed"][0]["story"] == "ABC-5185"
    assert [c["id"] for c in out["waiting_cards"]] == ["Q4", "Q9"]


# ── KB & sync health ──────────────────────────────────────────────────────────

def _status(**sources):
    return {"sources": sources, "updated_at": "2026-12-21T08:12:31+00:00", "ok": True,
            "kb_chunks": 108262}


def test_kb_health_happy_path_and_stale_warning():
    fresh = (NOW - timedelta(hours=2)).isoformat()
    out = dashboard.build_kb_health(_status(
        jira={"last_sync": fresh, "ok": True, "added": 40, "failed": 0}), 118463, now=NOW)
    assert out["chunks"] == 118463 and out["warnings"] == []
    assert out["sources"][0]["label"] == "Jira" and out["sources"][0]["added"] == 40

    stale = (NOW - timedelta(hours=30)).isoformat()
    out = dashboard.build_kb_health(_status(
        jira={"last_sync": stale, "ok": True, "added": 0, "failed": 0}), 118463, now=NOW)
    assert any("over a day ago" in w for w in out["warnings"])


def test_kb_health_failed_source_and_missing_record_warn_plainly():
    fresh = (NOW - timedelta(hours=1)).isoformat()
    out = dashboard.build_kb_health(_status(
        jira={"last_sync": fresh, "ok": False, "added": 0, "failed": 1}), None, now=NOW)
    assert out["sources"][0]["ok"] is False
    assert any("Jira sync did not finish cleanly" in w for w in out["warnings"])
    out = dashboard.build_kb_health(None, None, now=NOW)
    assert out["chunks"] is None and out["sources"] == [] and len(out["warnings"]) == 1


def test_chunk_count_reads_the_sqlite_file_not_the_index(tmp_path):
    db = tmp_path / "chroma.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE embeddings (id INTEGER, segment_id TEXT, embedding_id TEXT)")
    conn.executemany("INSERT INTO embeddings VALUES (?, 's', ?)", [(i, f"e{i}") for i in range(7)])
    conn.commit(); conn.close()
    assert dashboard._chunk_count(db) == 7
    assert dashboard._chunk_count(tmp_path / "missing.sqlite3") is None


def test_chunk_count_disk_cache_survives_a_cold_process(tmp_path, monkeypatch):
    db = tmp_path / "chroma.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE embeddings (id INTEGER, segment_id TEXT, embedding_id TEXT)")
    conn.executemany("INSERT INTO embeddings VALUES (?, 's', ?)", [(i, f"e{i}") for i in range(3)])
    conn.commit(); conn.close()
    cache = tmp_path / "kb-chunk-count.json"
    assert dashboard._chunk_count(db, cache) == 3
    dashboard._chunk_cache.clear()                       # a restarted service remembers nothing
    monkeypatch.setattr(dashboard.sqlite3, "connect",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
    assert dashboard._chunk_count(db, cache) == 3        # …but the stamped disk cache answers


def test_kb_health_falls_back_to_the_sync_records_chunk_count(tmp_path):
    status_file = tmp_path / "status.json"
    status_file.write_text(json.dumps(_status(
        jira={"last_sync": NOW.isoformat(), "ok": True, "added": 1, "failed": 0})), encoding="utf-8")
    out = dashboard.kb_health(status_path=status_file, chroma_db=tmp_path / "nope.sqlite3")
    assert out["chunks"] == 108262 and out["warnings"] == []


# ── Muse-hosted detection (F10) ───────────────────────────────────────────────

def test_claude_hosted_needs_default_provider_and_the_muse_status_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    monkeypatch.delenv("OAPW_PROVIDER", raising=False)
    assert system.claude_hosted() is False                    # standalone: no Muse folder
    (tmp_path / "muse").mkdir()
    (tmp_path / "muse" / "status.json").write_text("{}", encoding="utf-8")
    assert system.claude_hosted() is True                     # Muse sync pipeline present
    monkeypatch.setenv("OAPW_PROVIDER", "anthropic")
    assert system.claude_hosted() is False                    # a real provider was chosen


# ── Endpoints ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from oapw import project as projects
    from oapw.core.config import reset_config
    from oapw.team import llm
    import oapw.web.app as web_app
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


def test_dashboard_endpoints_answer_with_no_data_yet(client):
    d = client.get("/api/dashboard/decisions").json()
    assert d["total"] == 0 and d["groups"] == []
    assert client.get("/api/dashboard/outcomes").json() == {"rows": []}
    f = client.get("/api/dashboard/defects").json()
    assert f["waiting"] == 0 and f["filed_count"] == 0
    k = client.get("/api/dashboard/kb").json()
    assert k["sources"] == [] and k["warnings"]          # no sync record in a fresh home
    state = client.get("/api/state").json()
    assert state["claude_hosted"] is False
