"""The new browser agents in a real Chromium against a small fake app: cross-user data access,
OpenAPI contract, phone/tablet layouts, and trace/video recordings. The model is faked."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import approvals, board, dispatcher, llm
from oapw.team.agents import common
from oapw.team.agents.models import CriterionJudgment, ReviewJudgment

FLAGS = {"idor": True, "bad_schema": True}
LOGIN = b"""<html><head><meta name="viewport" content="width=device-width"></head><body><h1>Acme</h1>
<form method="post" action="/login"><input type="email" name="email"><input type="password" name="password">
<button type="submit">Sign in</button></form></body></html>"""
SPEC = {"openapi": "3.0.0", "info": {"version": "1"}, "paths": {
    "/api/jobs": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
        "type": "array", "items": {"type": "object", "required": ["id", "status"],
                                   "properties": {"id": {"type": "integer"}, "status": {"type": "string"}}}}}}}}}},
    "/api/health": {"get": {"responses": {"200": {"description": "ok"}}}}}}


class _App(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _user(self) -> str:
        cookie = self.headers.get("Cookie") or ""
        return next((u for u in ("alice", "bob") if f"session={u}" in cookie), "")

    def _send(self, code, body=b"", ctype="text/html", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        user = self._user()
        if self.path == "/openapi.json":
            return self._send(200, json.dumps(SPEC).encode(), "application/json")
        if self.path == "/api/health":
            return self._send(200, b'{"ok": true}', "application/json")
        if self.path == "/api/jobs":
            rows = [{"id": "1", "status": 3}] if FLAGS["bad_schema"] else [{"id": 1, "status": "open"}]
            return self._send(200, json.dumps(rows).encode(), "application/json")
        if self.path.startswith("/api/records/"):
            rid = self.path.rsplit("/", 1)[1]
            owner = "alice" if rid == "1001" else "bob"
            if not user or (not FLAGS["idor"] and user != owner):
                return self._send(403, b'{"error":"forbidden"}', "application/json")
            return self._send(200, json.dumps({"id": rid, "owner": owner, "notes": f"private notes of {owner}"}).encode(), "application/json")
        if not user:
            return self._send(200, LOGIN)
        if self.path == "/wide":
            return self._send(200, b"<html><body><div style='width:1400px'>wide table</div><a href='/' style='font-size:8px'>x</a></body></html>")
        rid = "1001" if user == "alice" else "2002"
        page = f"""<html><head><meta name="viewport" content="width=device-width"></head><body>
<nav><a href="/">Home</a></nav><h1>Hello {user}</h1><div id="r"></div>
<script>fetch('/api/records/{rid}').then(r => r.json()).then(d => document.getElementById('r').textContent = d.notes)</script>
</body></html>"""
        return self._send(200, page.encode())

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        form = self.rfile.read(length).decode()
        if self.path == "/login" and "password=pw" in form:
            user = "alice" if "alice" in form else "bob"
            return self._send(303, headers={"Location": "/", "Set-Cookie": f"session={user}; Path=/"})
        return self._send(200, LOGIN)


@pytest.fixture(scope="module")
def app_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _App)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def acme(tmp_path, monkeypatch, app_url):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setattr(common, "persona_secret", lambda slug, persona: "pw")
    monkeypatch.setattr(dispatcher, "_rag", lambda: None)

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is ReviewJudgment:
            return ReviewJudgment(verdict="failed", confidence=0.9, classification="real_bug", explanation="as recorded")
        if schema is CriterionJudgment:
            return CriterionJudgment(verdict="passed", confidence=0.9, explanation="ok")
        raise AssertionError(schema)
    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    reset_config()
    llm.reset()
    FLAGS.update(idor=True, bad_schema=True)
    p = projects.create("acme", "Acme")
    p.environments = {"qa": projects.Environment("qa", "full", {"web": app_url, "api": app_url},
                                                 openapi_url=f"{app_url}/openapi.json")}
    p.personas = [projects.Persona("alice", "qa", "alice@a.test", "manager", tenant="Tenant A"),
                  projects.Persona("bob", "qa", "bob@b.test", "manager", tenant="Tenant B")]
    projects.save(p)
    projects.activate("acme")
    return p


def _run(agent: str, spec: dict | None = None) -> board.WorkItem:
    task = board.create_task(f"{agent} check", "qa")
    item = board.add_item(task.id, agent, agent, spec or {})
    asyncio.run(dispatcher.dispatch_once(drain=True))
    return board.get_item(item.id)


def _criteria(item: board.WorkItem) -> dict[str, str]:
    from oapw.team.report import task_summary
    s = next(i for i in task_summary(item.task_id)["items"] if i["id"] == item.id)
    return {c["criterion"]: c["verdict"] for c in s["criteria"]}


def test_data_access_finds_a_record_readable_across_tenants():
    item = _run("data_access")
    crit = _criteria(item)
    leaked = [k for k, v in crit.items() if "/api/records/" in k and v == "failed"]
    assert item.verdict == "failed" and len(leaked) == 2, crit
    from oapw.team import recordings
    recs = recordings.files(item.evidence_dir)
    assert "trace" in recs and "video" in recs                       # kept: the item failed

    FLAGS["idor"] = False
    fixed = _run("data_access")
    assert fixed.verdict == "passed", _criteria(fixed)
    assert recordings.files(fixed.evidence_dir) == {}                # dropped: it passed


def test_contract_checks_status_and_schema_and_proposes_endpoint_knowledge():
    item = _run("contract")
    crit = _criteria(item)
    assert crit["GET /api/jobs: answer matches the schema"] == "failed"
    assert crit["GET /api/health: status 200 is documented"] == "passed"
    assert item.verdict == "failed"
    kb = [c for c in approvals.list_cards(kind="kb_proposal") if c.agent == "contract"]
    assert kb and "GET /api/jobs" in kb[0].body
    FLAGS["bad_schema"] = False
    assert _run("contract").verdict == "passed"
    assert len([c for c in approvals.list_cards(kind="kb_proposal") if c.agent == "contract"]) == 1   # no change, no new card


def test_responsive_flags_sideways_scrolling_on_a_phone():
    p = projects.current()
    p.key_pages = ["/wide"]
    projects.save(p)
    projects.activate("acme")
    item = _run("responsive", {"devices": ["iPhone 13"], "login": True})
    crit = _criteria(item)
    assert crit["[iPhone 13] home: fits the screen (no sideways scrolling)"] == "passed"
    assert crit["[iPhone 13] /wide: fits the screen (no sideways scrolling)"] == "failed"
    assert crit["[iPhone 13] /wide: has a mobile viewport"] == "failed"


def test_trace_viewer_is_served_locally(tmp_path):
    from fastapi.testclient import TestClient
    from oapw.web.app import create_app
    client = TestClient(create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False, manage_system=False, auth=False))
    r = client.get("/trace/index.html")
    assert r.status_code == 200 and "<html" in r.text.lower()
    assert client.get("/trace/../../../etc/passwd").status_code == 404
