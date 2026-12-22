"""R7 + R11 — approvals triage and run-detail paging.

Triage: open cards split into live decisions (grouped by story, longest-waiting
first), held and superseded/duplicates. The states are overrides in the
``card_triage`` table — a card itself is never rewritten — and the two seeded
states must be *proven from the card data* (Q14: a second bug draft from Q9's
work item; Q19: the open half of a KB proposal whose sibling was applied),
never assumed from card ids. The badge, the Dashboard panel and the Approvals
page all count the same live number.

Paging: a big run's detail payload carries the first page of items and the
latest events page, with totals; the paging helpers serve the rest, and an
item view from a page is identical to the one in the full summary.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import approvals, board, llm, report, triage
from oapw.team.store import connect


def card(cid, kind, title, task_id="", item_id="", status="open", asked_at="2026-12-19T10:00:00",
         body=""):
    return SimpleNamespace(id=cid, kind=kind, title=title, body=body, task_id=task_id,
                           item_id=item_id, status=status, asked_at=asked_at, agent="curator")


def task(tid, ref):
    return SimpleNamespace(id=tid, source_ref=ref, title=ref, env="qa",
                           status="done", created_at="2026-12-19T09:00:00")


# ── The pure builder ──────────────────────────────────────────────────────────

def test_view_groups_live_by_story_longest_waiting_first():
    cards = [
        card("Q9", "bug_draft", "Draft one", task_id="T11", asked_at="2026-12-19T09:00:00"),
        card("Q4", "bug_draft", "Draft two", task_id="T10", asked_at="2026-12-18T09:00:00"),
        card("Q5", "kb_proposal", "Note", task_id="T10", asked_at="2026-12-19T10:00:00"),
        card("Q1", "question", "Answered already", status="answered"),
    ]
    out = triage.build_view(cards, [task("T10", "ABC-5185"), task("T11", "ABC-5187")], {})
    assert out["counts"] == {"live": 3, "held": 0, "superseded": 0, "open": 3}
    # ABC-5185's oldest card (Q4, Dec 18) waited longest, so its group leads.
    assert [g["story"] for g in out["live_groups"]] == ["ABC-5185", "ABC-5187"]
    g = out["live_groups"][0]
    assert [c["id"] for c in g["cards"]] == ["Q4", "Q5"]       # oldest first inside the group
    assert g["oldest_days"] >= 1


def test_view_splits_held_and_superseded_out_of_live():
    cards = [card("Q4", "bug_draft", "A"), card("Q9", "bug_draft", "B"),
             card("Q14", "bug_draft", "C")]
    rows = {"Q4": {"state": "held", "note": "", "set_at": "2026-12-22T00:00:00"},
            "Q14": {"state": "superseded", "note": "Duplicate of Q9", "set_at": "2026-12-22T00:00:00"},
            "Q9": {"state": "", "note": "", "set_at": "2026-12-22T00:00:00"}}   # cleared = live
    out = triage.build_view(cards, [], rows)
    assert out["counts"] == {"live": 1, "held": 1, "superseded": 1, "open": 3}
    assert [c["id"] for c in out["held"]] == ["Q4"]
    assert out["superseded"][0]["triage_note"] == "Duplicate of Q9"
    assert triage.live_count(cards, rows) == 1


# ── The seed proofs: from the card data, never from the ids ──────────────────

def test_seed_proof_flags_the_second_draft_from_one_work_item():
    cards = [
        card("Q9", "bug_draft", "First draft", item_id="W116", asked_at="2026-12-19T09:54:31"),
        card("Q14", "bug_draft", "Second draft", item_id="W116", asked_at="2026-12-19T11:12:52"),
        card("Q11", "bug_draft", "Another item", item_id="W131"),
    ]
    proofs = dict((cid, (st, note)) for cid, st, note in triage.seed_proofs(cards))
    assert set(proofs) == {"Q14"}
    assert proofs["Q14"][0] == "superseded" and "Q9" in proofs["Q14"][1]


def test_seed_proof_flags_the_open_half_of_an_applied_kb_proposal():
    head = "ABC-4782 Portal session cookies expire within 1 day and are cleared on logout"
    cards = [
        card("Q18", "kb_proposal", f"{head}: Cognito cookies set by the portal expire within 1 day",
             item_id="W704", status="applied"),
        card("Q19", "kb_proposal", f"{head}: After logout no Cognito cookies remain",
             item_id="W704", status="open"),
        card("Q21", "kb_proposal", "ABC-5141 something else entirely", item_id="W743", status="open"),
    ]
    proofs = dict((cid, (st, note)) for cid, st, note in triage.seed_proofs(cards))
    assert set(proofs) == {"Q19"}
    assert proofs["Q19"][0] == "superseded" and "Q18" in proofs["Q19"][1]


def test_seed_proofs_find_nothing_without_the_evidence():
    cards = [
        card("Q14", "bug_draft", "Only draft from its item", item_id="W116"),
        card("Q19", "kb_proposal", "ABC-4782 cookies: the open half", item_id="W704", status="open"),
        card("Q18", "kb_proposal", "ABC-4782 cookies: still open too", item_id="W704", status="open"),
    ]
    assert triage.seed_proofs(cards) == []          # sibling not applied → no proof


# ── The store: persistence, idempotent seeding, the owner's word wins ─────────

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


def _bug(task_id, item_id, title, asked_order=0):
    return approvals.ask("bug_draft", "bug_reporter", title, "body",
                         ["File it in Jira", "Discard"], task_id=task_id, item_id=item_id)


def test_seed_and_status_edits_persist_and_never_override_the_owner(home):
    _activate("acme")
    t = board.create_task("ABC-5187", "qa", source="jira", source_ref="ABC-5187")
    item = board.add_item(t.id, "functional", "Ran the case")
    first = _bug(t.id, item.id, "[qa] First draft")
    second = _bug(t.id, item.id, "[qa] Same check drafted again")
    assert triage.seed_known() == 1                       # only the duplicate is seeded
    view = triage.approvals_view()
    assert view["counts"] == {"live": 1, "held": 0, "superseded": 1, "open": 2}
    assert triage.seed_known() == 0                       # idempotent
    # The owner brings the duplicate back to live; re-seeding must not re-mark it.
    triage.set_triage(second, "")
    assert triage.approvals_view()["counts"]["live"] == 2
    triage.seed_known()
    assert triage.approvals_view()["counts"]["live"] == 2
    # …and parking the first draft sticks across reads.
    triage.set_triage(first, "held")
    view = triage.approvals_view()
    assert view["counts"]["held"] == 1 and view["counts"]["live"] == 1
    assert [c["id"] for c in view["held"]] == [first]


def test_set_triage_guards(home):
    _activate("acme")
    with pytest.raises(KeyError):
        triage.set_triage("Q99", "held")
    t = board.create_task("ABC-1", "qa", source="jira", source_ref="ABC-1")
    qid = _bug(t.id, "", "[qa] A draft")
    with pytest.raises(ValueError):
        triage.set_triage(qid, "parked-ish")


# ── Endpoints: the grouped view, the badge's live count ───────────────────────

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


def test_triage_endpoints_and_live_badge_count(client):
    t = board.create_task("ABC-5187", "qa", source="jira", source_ref="ABC-5187")
    item = board.add_item(t.id, "functional", "Ran the case")
    _bug(t.id, item.id, "[qa] First draft")
    dup = _bug(t.id, item.id, "[qa] Same check drafted again")
    view = client.get("/api/cards/triage").json()
    assert view["counts"] == {"live": 1, "held": 0, "superseded": 1, "open": 2}
    assert client.get("/api/state").json()["open_cards"] == 1      # live only
    dash = client.get("/api/dashboard/decisions").json()
    assert dash["total"] == 1 and dash["parked"] == {"held": 0, "superseded": 1}
    r = client.post(f"/api/cards/{dup}/triage", json={"state": ""})
    assert r.status_code == 200 and r.json()["triage"] == ""
    assert client.get("/api/state").json()["open_cards"] == 2
    assert client.post("/api/cards/Q99/triage", json={"state": "held"}).status_code == 404
    assert client.post(f"/api/cards/{dup}/triage", json={"state": "nope"}).status_code == 400


# ── R11: run-detail paging bounds ─────────────────────────────────────────────

def _big_run(n_items=250, n_events=30):
    t = board.create_task("ABC-9999", "qa", source="jira", source_ref="ABC-9999")
    ids = [board.add_item(t.id, "functional", f"Case {i}").id for i in range(n_items)]
    for i in range(n_events):
        board.event("tester", "note", f"event {i}", task_id=t.id)
    return t, ids


def test_task_items_pages_are_bounded_and_complete(home):
    _activate("acme")
    t, ids = _big_run()
    p1 = report.task_items(t.id)
    assert p1["total"] == 250 and len(p1["items"]) == report.ITEMS_PAGE
    assert [v["id"] for v in p1["items"]] == ids[:100]
    p3 = report.task_items(t.id, offset=200, limit=100)
    assert [v["id"] for v in p3["items"]] == ids[200:]
    capped = report.task_items(t.id, offset=0, limit=9999)
    assert capped["limit"] == report.MAX_PAGE and len(capped["items"]) == 250
    one = report.task_item(t.id, ids[249])
    assert one is not None and one["id"] == ids[249]
    assert report.task_item(t.id, "W99999") is None
    with pytest.raises(KeyError):
        report.task_items("T9999")


def test_task_events_pages_walk_back_from_the_newest(home):
    _activate("acme")
    t, _ = _big_run(n_items=3, n_events=30)
    total = board.event_count(t.id)
    assert total >= 30
    first = report.task_events(t.id, offset=0, limit=10)
    assert first["total"] == total and len(first["events"]) == 10
    assert first["events"][-1]["detail"] == "event 29"          # newest page ends at the latest
    older = report.task_events(t.id, offset=10, limit=10)
    assert older["events"][-1]["detail"] == "event 19"
    assert {e["detail"] for e in first["events"]}.isdisjoint(
        e["detail"] for e in older["events"] if e["detail"].startswith("event "))


def test_run_detail_payload_is_trimmed_to_the_first_page(client):
    t, ids = _big_run(n_items=250, n_events=5)
    s = client.get(f"/api/tasks/{t.id}").json()
    assert s["items_total"] == 250 and len(s["items"]) == report.ITEMS_PAGE
    assert s["events_total"] >= 5 and len(s["events"]) <= report.EVENTS_PAGE
    page = client.get(f"/api/tasks/{t.id}/items", params={"offset": 100, "limit": 50}).json()
    assert page["total"] == 250 and [v["id"] for v in page["items"]] == ids[100:150]
    one = client.get(f"/api/tasks/{t.id}/items/{ids[249]}")
    assert one.status_code == 200 and one.json()["id"] == ids[249]
    assert client.get(f"/api/tasks/{t.id}/items/W99999").status_code == 404
    ev = client.get(f"/api/tasks/{t.id}/events", params={"limit": 5}).json()
    assert ev["total"] == s["events_total"] and len(ev["events"]) == 5
    assert client.get("/api/tasks/T9999/items").status_code == 404


def test_triage_table_exists_in_a_fresh_database(home):
    _activate("acme")
    conn = connect()
    try:
        conn.execute("INSERT INTO card_triage (card_id, state, note, set_at)"
                     " VALUES ('Q1', 'held', '', '2026-12-22T00:00:00')")
        assert triage.triage_map()["Q1"]["state"] == "held"
    finally:
        conn.close()
