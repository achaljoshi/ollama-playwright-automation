"""Issue #25 — filing/sync integrity: attachment failures surface, TMS
identity is stable, traceability paths normalized, delete failures logged."""

from __future__ import annotations

import logging

import pytest
from oapw.team.jira_file import FilingError, _attach
from oapw.team.tms import _identity


class _Resp:
    def __init__(self, status):
        self.status_code = status
        self.text = "nope"


class _Client:
    def __init__(self, status):
        self.status = status

    def post(self, url, headers=None, files=None):
        return _Resp(self.status)


def test_attach_raises_on_refusal(tmp_path):
    f = tmp_path / "shot.png"
    f.write_bytes(b"\x89PNG")
    with pytest.raises(FilingError, match="refused the attachment"):
        _attach(_Client(413), "ABC-1", [str(f)])  # type: ignore[arg-type]
    _attach(_Client(200), "ABC-1", [str(f)])  # type: ignore[arg-type]


def test_tms_identity_uses_project_and_item_not_title():
    class TM:
        project_key = "QA"
    a = _identity(TM(), {"item": "I1", "title": "Same title"})
    b = _identity(TM(), {"item": "I2", "title": "Same title"})
    assert a != b and a == "QA:I1"
    assert _identity(TM(), {"title": "Only title"}) == "QA:Only title"


def test_traceability_normalizes_paths(tmp_path):
    from oapw.enterprise.traceability import TraceabilityStore
    store = TraceabilityStore(db_path=tmp_path / "trace.db")
    store.link_test(test_path=".\\tests\\test_login.py", jira_ids=["ABC-1"], confluence_ids=[])
    store.link_test(test_path="tests/test_login.py", jira_ids=["ABC-1"], confluence_ids=[])
    assert store.tests_for_ticket("ABC-1") == ["tests/test_login.py"]


def test_delete_ids_logs_failures(caplog):
    from oapw.knowledge.vector_store import KnowledgeStore
    store = KnowledgeStore(data_dir=None, embedding_service=object())
    store._get_collection = lambda: (_ for _ in ()).throw(RuntimeError("corrupt"))  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        n = store.delete_ids(["a", "b"])
    assert n == 2
    assert any("vector delete" in r.message for r in caplog.records)
