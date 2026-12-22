"""The Ask bridge queue: enqueue → pending → answered/failed, per project, persisted in team.db."""

from __future__ import annotations

import pytest
from oapw.team import ask_queue


def test_enqueue_returns_pending_row_with_id():
    row = ask_queue.enqueue("acme-portal", "When does a badge deactivate?", "jira")
    assert row["id"].startswith("A")
    assert row["status"] == "pending"
    assert row["project"] == "acme-portal"
    assert row["question"] == "When does a badge deactivate?"
    assert row["source"] == "jira"
    assert row["answer"] == "" and row["sources"] == [] and row["answered_at"] == ""
    assert row["asked_at"]


def test_enqueue_rejects_blank_question():
    with pytest.raises(ValueError):
        ask_queue.enqueue("acme-portal", "   ")


def test_list_filters_by_project_and_status_newest_first():
    ask_queue.enqueue("acme-portal", "first?")
    second = ask_queue.enqueue("acme-portal", "second?")
    ask_queue.enqueue("other", "someone else's?")
    ask_queue.answer_question(second["id"], "Because it does. [1]",
                              [{"n": 1, "title": "T", "source": "jira", "url": "", "file": "", "text": "x"}])
    rows = ask_queue.list_questions("acme-portal")
    assert [r["question"] for r in rows] == ["second?", "first?"]
    assert [r["question"] for r in ask_queue.list_questions("acme-portal", status="pending")] == ["first?"]
    assert [r["question"] for r in ask_queue.list_questions("acme-portal", status="answered")] == ["second?"]
    assert ask_queue.list_questions("other")[0]["question"] == "someone else's?"


def test_answer_roundtrip_keeps_sources_and_stamps_time():
    row = ask_queue.enqueue("acme-portal", "q?")
    done = ask_queue.answer_question(row["id"], "The answer. [1]",
                                     [{"n": 1, "title": "Doc", "source": "confluence",
                                       "url": "https://x", "file": "", "text": "body"}])
    assert done["status"] == "answered" and done["answered_at"]
    got = ask_queue.get_question(row["id"])
    assert got["answer"] == "The answer. [1]"
    assert got["sources"][0]["title"] == "Doc"


def test_fail_marks_failed_with_reason():
    row = ask_queue.enqueue("acme-portal", "unanswerable?")
    done = ask_queue.fail_question(row["id"], "Nothing in the KB covers this.")
    assert done["status"] == "failed" and done["answer"] == "Nothing in the KB covers this."
    assert done["answered_at"]


def test_requeue_resets_a_finished_row_so_it_can_be_answered_again():
    row = ask_queue.enqueue("acme-portal", "q?")
    ask_queue.answer_question(row["id"], "old answer", [{"n": 1, "title": "T", "source": "jira",
                                                         "url": "", "file": "", "text": "x"}])
    back = ask_queue.requeue_question(row["id"])
    assert back["status"] == "pending"
    assert back["answer"] == "" and back["sources"] == [] and back["answered_at"] == ""
    done = ask_queue.answer_question(row["id"], "new answer")
    assert done["status"] == "answered" and done["answer"] == "new answer"


def test_requeue_rejects_pending_and_unknown_rows():
    row = ask_queue.enqueue("acme-portal", "q?")
    with pytest.raises(ValueError, match="already pending"):
        ask_queue.requeue_question(row["id"])
    with pytest.raises(ValueError, match="No such question"):
        ask_queue.requeue_question("A9999")


def test_cannot_answer_twice_or_unknown_id():
    row = ask_queue.enqueue("acme-portal", "q?")
    ask_queue.answer_question(row["id"], "done")
    with pytest.raises(ValueError, match="already answered"):
        ask_queue.answer_question(row["id"], "again")
    with pytest.raises(ValueError, match="No such question"):
        ask_queue.fail_question("A9999", "nope")
    assert ask_queue.get_question("A9999") is None


def test_api_enqueues_and_serves_the_queue(monkeypatch):
    """POST /api/ask must not call a model: it enqueues and returns pending."""
    from fastapi.testclient import TestClient
    from oapw import project as projects
    from oapw.web.app import create_app

    p = projects.Project(slug="acme-portal", name="Acme Portal")
    monkeypatch.setattr(projects, "current", lambda: p)
    app = create_app(port=7130, extra_hosts=("testserver",),
                     start_scheduler=False, manage_system=False, auth=False)
    client = TestClient(app)
    client.headers["X-OAPW-Token"] = app.state.token
    r = client.post("/api/ask", json={"question": "What deactivates a badge?", "source": ""})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending" and body["question"] == "What deactivates a badge?"

    listed = client.get("/api/ask").json()["questions"]
    assert [x["id"] for x in listed] == [body["id"]]
    detail = client.get(f"/api/ask/{body['id']}").json()
    assert detail["status"] == "pending"
    assert client.get("/api/ask/A9999").status_code == 404
    assert client.post("/api/ask", json={"question": " "}).status_code == 400
