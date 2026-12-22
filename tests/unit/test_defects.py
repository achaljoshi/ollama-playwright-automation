"""R4 — the defect register: bug-draft cards, the filed-bugs ledger and defects
filed outside the app (the AJ staging filings) in one list, with owner-set
lifecycle statuses persisted in the app's own store.

The builder is pure, so the unification rules are pinned without a database:
an open draft waits, a "Discard" answer discards, a ledger row files its card,
two drafts from the same work item flag the later as a likely duplicate (never
dropped), external rows merge with ledger rows on the Jira key, and overrides
steer — but never invent — entries. The store tests then pin seeding
(idempotent, Freedom-only) and status persistence for both entry kinds.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import approvals, board, defects, llm
from oapw.team.store import connect


def card(cid, title, task_id="", item_id="", status="open", payload=None, body="",
         asked_at="2026-12-19T10:00:00", answered_at="", answer_label="", answer_note=""):
    return SimpleNamespace(id=cid, kind="bug_draft", title=title, body=body, task_id=task_id,
                           item_id=item_id, payload=payload or {}, status=status,
                           asked_at=asked_at, answered_at=answered_at,
                           answer_label=answer_label, answer_note=answer_note)


def task(tid, ref):
    return SimpleNamespace(id=tid, source_ref=ref, title=ref, env="qa",
                           status="done", created_at="2026-12-19T09:00:00")


def ext(id_, **kw):
    row = {"id": id_, "source": "external", "ref": "", "story": "", "title": "",
           "severity": "", "jira_key": "", "jira_url": "", "status": "filed",
           "note": "", "task_id": "", "created_at": "2026-12-22T00:00:00",
           "updated_at": "2026-12-22T00:00:00"}
    row.update(kw)
    return row


# ── The pure builder ──────────────────────────────────────────────────────────

def test_open_drafts_wait_and_carry_story_and_severity():
    cards = [card("Q4", "[qa] Acceptance completes with unsigned forms", task_id="T10",
                  payload={"summary": "Acceptance completes with unsigned forms",
                           "description": "Steps to reproduce:\n1. Sign in\n\nExpected: blocked\nActual: completed\nSeverity (suggested): High"})]
    out = defects.build_register(cards, [task("T10", "CH-5185")], [], [])
    (e,) = out["entries"]
    assert e["status"] == "draft" and e["story"] == "CH-5185" and e["severity"] == "High"
    assert e["title"] == "Acceptance completes with unsigned forms"     # payload summary wins
    assert out["counts"]["draft"] == 1 and out["total"] == 1


def test_discard_answer_discards_and_other_answers_hold_with_a_note():
    cards = [card("Q8", "Signature step", task_id="T11", status="applied",
                  answer_label="Discard", answer_note="Reclassified NOT-A-DEFECT"),
             card("Q7", "Something else", task_id="T11", status="answered",
                  answer_label="File it in Jira")]
    out = defects.build_register(cards, [task("T11", "CH-5187")], [], [])
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q8"]["status"] == "discarded" and "NOT-A-DEFECT" in by_id["Q8"]["note"]
    assert by_id["Q7"]["status"] == "held" and "no filing is recorded" in by_id["Q7"]["note"]


def test_ledger_row_files_its_card_and_a_lone_row_stands_as_a_stub():
    cards = [card("Q4", "Draft title", task_id="T10")]
    filed = [{"key": "AJ-9", "card_id": "Q4", "task_id": "T10", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T10:00:00", "retested": ""},
             {"key": "AJ-10", "card_id": "", "task_id": "T10", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T11:00:00", "retested": ""}]
    out = defects.build_register(cards, [task("T10", "CH-5185")], filed, [],
                                 jira_base="https://j.example")
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q4"]["status"] == "filed" and by_id["Q4"]["jira_key"] == "AJ-9"
    assert by_id["Q4"]["jira_url"] == "https://j.example/browse/AJ-9"
    assert by_id["AJ-10"]["source"] == "filed" and by_id["AJ-10"]["status"] == "filed"


def test_two_drafts_from_one_check_flag_the_later_as_a_likely_duplicate():
    cards = [card("Q9", "Progress lost on re-entry", task_id="T11", item_id="W116",
                  asked_at="2026-12-19T09:54:31"),
             card("Q14", "Re-entry preserves order", task_id="T11", item_id="W116",
                  asked_at="2026-12-19T11:12:52"),
             card("Q11", "Offline re-entry", task_id="T12", item_id="W131")]
    out = defects.build_register(cards, [task("T11", "CH-5187"), task("T12", "CH-5186")], [], [])
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q14"]["duplicate_of"] == "Q9"
    assert by_id["Q9"]["duplicate_of"] == "" and by_id["Q11"]["duplicate_of"] == ""
    assert out["total"] == 3                       # nothing is silently dropped


def test_external_rows_stand_alone_and_merge_with_the_ledger_on_the_key():
    stored = [ext("AJ-1", story="FN-7803", jira_key="AJ-1", title="Audit trail gap",
                  severity="Major", jira_url="https://j.example/browse/AJ-1"),
              ext("AJ-9", story="CH-1", jira_key="AJ-9", title="Richer external title")]
    filed = [{"key": "AJ-9", "card_id": "", "task_id": "", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T10:00:00", "retested": ""}]
    out = defects.build_register([], [], filed, stored)
    by_id = {e["id"]: e for e in out["entries"]}
    assert out["total"] == 2
    assert by_id["AJ-1"]["source"] == "external" and by_id["AJ-1"]["severity"] == "Major"
    assert by_id["AJ-9"]["title"] == "Richer external title"      # merged, not duplicated


def test_override_steers_an_entry_but_never_invents_one():
    cards = [card("Q4", "Draft", task_id="T10")]
    stored = [{"id": "ovr:Q4", "source": "override", "ref": "Q4", "status": "held",
               "created_at": "2026-12-22T12:00:00", "updated_at": "2026-12-22T12:00:00"},
              {"id": "ovr:Q99", "source": "override", "ref": "Q99", "status": "held",
               "created_at": "2026-12-22T12:00:00", "updated_at": "2026-12-22T12:00:00"}]
    out = defects.build_register(cards, [task("T10", "CH-5185")], [], stored)
    assert out["total"] == 1 and out["entries"][0]["status"] == "held"
    assert out["entries"][0]["updated_at"] == "2026-12-22T12:00:00"


def test_dashboard_summary_counts_from_the_register():
    reg = defects.build_register(
        [card("Q4", "Waiting draft", task_id="T10"),
         card("Q8", "Designed", task_id="T10", status="applied", answer_label="Discard")],
        [task("T10", "CH-5185")], [],
        [ext("AJ-1", story="FN-7803", jira_key="AJ-1", title="Filed outside")])
    s = defects.dashboard_summary(reg)
    assert s["waiting"] == 1 and s["waiting_cards"][0]["id"] == "Q4"
    assert s["filed_count"] == 1 and s["filed"][0]["key"] == "AJ-1"   # AJ filings count now
    assert s["discarded"] == 1 and s["total"] == 3


# ── The store: seeding and status edits ───────────────────────────────────────

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    reset_config()
    llm.reset()
    yield tmp_path


def _activate(slug):
    p = projects.create(slug, slug.title())
    projects.save(p)
    projects.activate(slug)


def test_seed_is_freedom_only_and_idempotent(home):
    _activate("acme")
    assert defects.register()["total"] == 0          # register() never seeds a non-Freedom project
    conn = connect()
    try:
        assert defects.seed_external(conn, "acme") == 0
        assert defects.seed_external(conn, "freedom") == len(defects.EXTERNAL_SEED)
        assert defects.seed_external(conn, "freedom") == 0          # re-run adds nothing
    finally:
        conn.close()


def test_freedom_register_seeds_the_aj_filings_and_the_held_draft(home):
    _activate("freedom")
    reg = defects.register()
    by_id = {e["id"]: e for e in reg["entries"]}
    assert set(by_id) == {"AJ-1", "AJ-2", "AJ-3", "AJ-4", "SCN-02"}
    assert by_id["AJ-3"]["story"] == "CH-4802" and by_id["AJ-3"]["status"] == "filed"
    assert by_id["AJ-4"]["jira_url"].endswith("/browse/AJ-4")
    assert by_id["SCN-02"]["status"] == "held" and by_id["SCN-02"]["severity"] == "Major"
    assert reg["counts"] == {"draft": 0, "held": 1, "filed": 4,
                             "moved": 0, "retested": 0, "discarded": 0}


def test_status_edits_persist_for_external_and_card_entries(home):
    _activate("freedom")
    task = board.create_task("CH-5185", "qa", source="jira", source_ref="CH-5185")
    qid = approvals.ask("bug_draft", "bug_reporter", "[qa] A real draft", "body",
                        ["File it in Jira", "Discard"], task_id=task.id,
                        payload={"summary": "A real draft"})
    moved = defects.set_status("AJ-1", "moved")
    assert moved["status"] == "moved"
    defects.set_status(qid, "held")
    reg = defects.register()
    by_id = {e["id"]: e for e in reg["entries"]}
    assert by_id["AJ-1"]["status"] == "moved"                       # on the external row itself
    assert by_id[qid]["status"] == "held"                           # via an override row
    # …and re-seeding (register() seeds on every read) never resets either.
    assert defects.register()["counts"]["moved"] == 1
    conn = connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM defect_register"
                            " WHERE source='external'").fetchone()[0] == len(defects.EXTERNAL_SEED)
    finally:
        conn.close()


def test_set_status_rejects_unknown_status_and_unknown_entry(home):
    _activate("freedom")
    with pytest.raises(ValueError):
        defects.set_status("AJ-1", "closed-ish")
    with pytest.raises(KeyError):
        defects.set_status("AJ-99", "held")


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


def test_defects_endpoints_answer_and_guard(client):
    d = client.get("/api/defects").json()
    assert d["total"] == 0 and d["entries"] == [] and len(d["statuses"]) == 6
    assert client.post("/api/defects/AJ-99/status", json={"status": "held"}).status_code == 404
    assert client.post("/api/defects/Q1/status", json={"status": "nope"}).status_code == 400
    f = client.get("/api/dashboard/defects").json()
    assert f["waiting"] == 0 and f["filed_count"] == 0 and f["total"] == 0
