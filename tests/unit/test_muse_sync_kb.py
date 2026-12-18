"""Muse KB sync runner: Jira/Confluence delegate to the canonical connector path."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from oapw.knowledge import connectors, service
from oapw.project import profile

_SPEC = importlib.util.spec_from_file_location(
    "sync_kb", Path(__file__).resolve().parents[2] / "scripts" / "muse" / "sync_kb.py")
assert _SPEC and _SPEC.loader
sync_kb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sync_kb)


def make_project() -> profile.Project:
    jira = profile.ConnectorConfig("jira", "jira", "Jira", settings={"queries": ["project = FN"]})
    return profile.Project(slug="demo", name="Demo",
                           knowledge=profile.KnowledgeSources(connectors=[jira]))


async def test_jira_sync_delegates_to_service_sync(monkeypatch):
    calls = []

    async def fake_sync(conn_ids, log, full=False):
        calls.append(list(conn_ids))
        return {"jira": {"added": 7, "errors": 0}}

    monkeypatch.setattr(service, "sync_connectors", fake_sync)
    outcome = await sync_kb._sync_jira(make_project())
    assert calls == [["jira"]]
    assert outcome == {"total": 1, "added": 7, "failed": 0, "errors": []}


async def test_connector_failure_surfaces_redacted_detail(monkeypatch):
    async def fake_sync(conn_ids, log, full=False):
        return {"jira": {"error": "Atlassian answered 401 (token=abcdefghij123456)"}}

    monkeypatch.setattr(service, "sync_connectors", fake_sync)
    outcome = await sync_kb._sync_jira(make_project())
    assert outcome["failed"] == 1
    assert "401" in outcome["errors"][0]
    assert "abcdefghij123456" not in outcome["errors"][0]


async def test_missing_connector_is_an_error_not_a_silent_pass():
    project = profile.Project(slug="demo", name="Demo",
                              knowledge=profile.KnowledgeSources(connectors=[]))
    outcome = await sync_kb._sync_confluence(project)
    assert outcome["failed"] == 1
    assert "no enabled confluence connector" in outcome["errors"][0]
