"""R4 — the defect register: bug-draft cards, the filed-bugs ledger and defects
filed outside the app in one list, with owner-set
lifecycle statuses persisted in the app's own store.

The builder is pure, so the unification rules are pinned without a database:
an open draft waits, a "Discard" answer discards, a ledger row files its card,
two drafts from the same work item flag the later as a likely duplicate (never
dropped), external rows merge with ledger rows on the Jira key, and overrides
steer — but never invent — entries. The store tests then pin that nothing is
seeded, recording an external defect, and status persistence for both entry kinds.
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
    out = defects.build_register(cards, [task("T10", "ABC-5185")], [], [])
    (e,) = out["entries"]
    assert e["status"] == "draft" and e["story"] == "ABC-5185" and e["severity"] == "High"
    assert e["title"] == "Acceptance completes with unsigned forms"     # payload summary wins
    assert out["counts"]["draft"] == 1 and out["total"] == 1


def test_discard_answer_discards_and_other_answers_hold_with_a_note():
    cards = [card("Q8", "Signature step", task_id="T11", status="applied",
                  answer_label="Discard", answer_note="Reclassified NOT-A-DEFECT"),
             card("Q7", "Something else", task_id="T11", status="answered",
                  answer_label="File it in Jira")]
    out = defects.build_register(cards, [task("T11", "ABC-5187")], [], [])
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q8"]["status"] == "discarded" and "NOT-A-DEFECT" in by_id["Q8"]["note"]
    assert by_id["Q7"]["status"] == "held" and "no filing is recorded" in by_id["Q7"]["note"]


def test_ledger_row_files_its_card_and_a_lone_row_stands_as_a_stub():
    cards = [card("Q4", "Draft title", task_id="T10")]
    filed = [{"key": "QAS-9", "card_id": "Q4", "task_id": "T10", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T10:00:00", "retested": ""},
             {"key": "QAS-10", "card_id": "", "task_id": "T10", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T11:00:00", "retested": ""}]
    out = defects.build_register(cards, [task("T10", "ABC-5185")], filed, [],
                                 jira_base="https://j.example")
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q4"]["status"] == "filed" and by_id["Q4"]["jira_key"] == "QAS-9"
    assert by_id["Q4"]["jira_url"] == "https://j.example/browse/QAS-9"
    assert by_id["QAS-10"]["source"] == "filed" and by_id["QAS-10"]["status"] == "filed"


def test_two_drafts_from_one_check_flag_the_later_as_a_likely_duplicate():
    cards = [card("Q9", "Progress lost on re-entry", task_id="T11", item_id="W116",
                  asked_at="2026-12-19T09:54:31"),
             card("Q14", "Re-entry preserves order", task_id="T11", item_id="W116",
                  asked_at="2026-12-19T11:12:52"),
             card("Q11", "Offline re-entry", task_id="T12", item_id="W131")]
    out = defects.build_register(cards, [task("T11", "ABC-5187"), task("T12", "ABC-5186")], [], [])
    by_id = {e["id"]: e for e in out["entries"]}
    assert by_id["Q14"]["duplicate_of"] == "Q9"
    assert by_id["Q9"]["duplicate_of"] == "" and by_id["Q11"]["duplicate_of"] == ""
    assert out["total"] == 3                       # nothing is silently dropped


def test_external_rows_stand_alone_and_merge_with_the_ledger_on_the_key():
    stored = [ext("QAS-1", story="ABC-7803", jira_key="QAS-1", title="Audit trail gap",
                  severity="Major", jira_url="https://j.example/browse/QAS-1"),
              ext("QAS-9", story="ABC-1", jira_key="QAS-9", title="Richer external title")]
    filed = [{"key": "QAS-9", "card_id": "", "task_id": "", "item_id": "",
              "env": "qa", "filed_at": "2026-12-22T10:00:00", "retested": ""}]
    out = defects.build_register([], [], filed, stored)
    by_id = {e["id"]: e for e in out["entries"]}
    assert out["total"] == 2
    assert by_id["QAS-1"]["source"] == "external" and by_id["QAS-1"]["severity"] == "Major"
    assert by_id["QAS-9"]["title"] == "Richer external title"      # merged, not duplicated


def test_override_steers_an_entry_but_never_invents_one():
    cards = [card("Q4", "Draft", task_id="T10")]
    stored = [{"id": "ovr:Q4", "source": "override", "ref": "Q4", "status": "held",
               "created_at": "2026-12-22T12:00:00", "updated_at": "2026-12-22T12:00:00"},
              {"id": "ovr:Q99", "source": "override", "ref": "Q99", "status": "held",
               "created_at": "2026-12-22T12:00:00", "updated_at": "2026-12-22T12:00:00"}]
    out = defects.build_register(cards, [task("T10", "ABC-5185")], [], stored)
    assert out["total"] == 1 and out["entries"][0]["status"] == "held"
    assert out["entries"][0]["updated_at"] == "2026-12-22T12:00:00"


def test_dashboard_summary_counts_from_the_register():
    reg = defects.build_register(
        [card("Q4", "Waiting draft", task_id="T10"),
         card("Q8", "Designed", task_id="T10", status="applied", answer_label="Discard")],
        [task("T10", "ABC-5185")], [],
        [ext("QAS-1", story="ABC-7803", jira_key="QAS-1", title="Filed outside")])
    s = defects.dashboard_summary(reg)
    assert s["waiting"] == 1 and s["waiting_cards"][0]["id"] == "Q4"
    assert s["filed_count"] == 1 and s["filed"][0]["key"] == "QAS-1"   # external filings count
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


def test_a_new_project_register_starts_empty(home):
    _activate("acme")
    assert defects.register()["total"] == 0          # nothing is ever seeded
    assert not hasattr(defects, "EXTERNAL_SEED")


def _record_two():
    defects.add_external({"id": "QAS-1", "jira_key": "QAS-1", "story": "ABC-12",
                          "title": "Audit trail misses a settings change", "severity": "Major",
                          "jira_url": "https://acme.atlassian.net/browse/QAS-1"})
    defects.add_external({"id": "DRAFT-2", "title": "Duplicate email passes the email step",
                          "severity": "Major", "status": "held", "note": "Held by the owner."})


def test_add_external_records_and_updates_without_duplicating(home):
    _activate("acme")
    _record_two()
    reg = defects.register()
    by_id = {e["id"]: e for e in reg["entries"]}
    assert set(by_id) == {"QAS-1", "DRAFT-2"}
    assert by_id["QAS-1"]["status"] == "filed" and by_id["QAS-1"]["story"] == "ABC-12"
    assert by_id["DRAFT-2"]["status"] == "held"
    again = defects.add_external({"id": "QAS-1", "jira_key": "QAS-1", "title": "Retitled"})
    assert again["title"] == "Retitled"
    assert defects.register()["total"] == 2


@pytest.mark.parametrize("entry", [
    {"id": "", "title": "x"},
    {"id": "QAS-1", "title": ""},
    {"id": "bad id!", "title": "x"},
    {"id": "QAS-1", "title": "x", "status": "closed-ish"},
    {"id": "QAS-1", "title": "x", "jira_url": "javascript:alert(1)"},
    {"id": "QAS-1", "title": "x", "story": "not a key"},
])
def test_add_external_rejects_bad_input(home, entry):
    _activate("acme")
    with pytest.raises(ValueError):
        defects.add_external(entry)


def test_status_edits_persist_for_external_and_card_entries(home):
    _activate("acme")
    _record_two()
    task = board.create_task("ABC-5185", "qa", source="jira", source_ref="ABC-5185")
    qid = approvals.ask("bug_draft", "bug_reporter", "[qa] A real draft", "body",
                        ["File it in Jira", "Discard"], task_id=task.id,
                        payload={"summary": "A real draft"})
    moved = defects.set_status("QAS-1", "moved")
    assert moved["status"] == "moved"
    defects.set_status(qid, "held")
    reg = defects.register()
    by_id = {e["id"]: e for e in reg["entries"]}
    assert by_id["QAS-1"]["status"] == "moved"                      # on the external row itself
    assert by_id[qid]["status"] == "held"                           # via an override row
    assert defects.register()["counts"]["moved"] == 1
    conn = connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM defect_register"
                            " WHERE source='external'").fetchone()[0] == 2
    finally:
        conn.close()


def test_set_status_rejects_unknown_status_and_unknown_entry(home):
    _activate("acme")
    _record_two()
    with pytest.raises(ValueError):
        defects.set_status("QAS-1", "closed-ish")
    with pytest.raises(KeyError):
        defects.set_status("QAS-99", "held")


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
    assert client.post("/api/defects/QAS-99/status", json={"status": "held"}).status_code == 404
    assert client.post("/api/defects/Q1/status", json={"status": "nope"}).status_code == 400
    r = client.post("/api/defects/external", json={"id": "QAS-7", "jira_key": "QAS-7", "title": "Filed by hand"})
    assert r.status_code == 200 and r.json()["status"] == "filed"
    assert client.post("/api/defects/external", json={"id": "x y", "title": "t"}).status_code == 400
    assert client.get("/api/defects").json()["total"] == 1
    f = client.get("/api/dashboard/defects").json()
    assert f["waiting"] == 0 and f["filed_count"] == 1 and f["total"] == 1
