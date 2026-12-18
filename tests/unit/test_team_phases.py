"""Phases 3–6: documents, connectors, learned knowledge, regression suite, schedules, insights, bug filing."""

from __future__ import annotations

import datetime as dt
import io
import zipfile

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.knowledge import connectors, documents, learned
from oapw.team import agents as registry
from oapw.team import approvals, board, dispatcher, llm, schedules, suite
from oapw.team.agents.base import AgentResult, QaAgent


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setattr(dispatcher, "_rag", lambda: None)
    reset_config()
    llm.reset()
    p = projects.create("acme", "Acme")
    p.environments = {"qa": projects.Environment("qa", "full", {"web": "https://qa.acme.test", "api": "https://api.qa.acme.test"})}
    p.web_service, p.api_service = "web", "api"
    projects.save(p)
    projects.activate("acme")
    yield tmp_path
    for name in ("functional",):
        registry.unregister(name)


# ── Documents ─────────────────────────────────────────────────────────────────

def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def test_extract_office_and_text_formats():
    docx = _zip({"word/document.xml": "<w:document><w:p><w:r><w:t>Workers must have a licence</w:t></w:r></w:p>"
                                      "<w:p><w:t>Second &amp; last</w:t></w:p></w:document>"})
    assert "Workers must have a licence\nSecond & last" in documents.extract_text("spec.docx", docx)
    pptx = _zip({"ppt/slides/slide2.xml": "<a:p><a:t>Two</a:t></a:p>", "ppt/slides/slide1.xml": "<a:p><a:t>One</a:t></a:p>"})
    text = documents.extract_text("deck.pptx", pptx)
    assert text.index("One") < text.index("Two")
    html = b"<html><script>evil()</script><h1>Title</h1><p>Body</p></html>"
    out = documents.extract_text("page", html, ext=".html")
    assert "Title" in out and "evil" not in out
    with pytest.raises(documents.DocumentError):
        documents.extract_text("virus.exe", b"MZ")


def test_chunking_keeps_overlap_and_size():
    text = "\n\n".join(f"Paragraph {i} " + "x" * 300 for i in range(20))
    chunks = documents.chunk_text(text, size=1000, overlap=100)
    assert len(chunks) > 5 and all(len(c) <= 1300 for c in chunks)
    assert documents.chunk_text("") == []


# ── Connectors ────────────────────────────────────────────────────────────────

def test_connector_catalogue_and_validation():
    types = {t["type"] for t in connectors.describe()}
    assert {"jira", "confluence", "github", "gitlab", "bitbucket", "sharepoint", "upload", "webpage"} == types
    p = projects.current()
    conn = projects.ConnectorConfig("jira", "jira", settings={"site_url": "https://x.atlassian.net"})
    assert set(connectors.missing(p, conn)) == {"Account email", "API token", "JQL queries"}
    assert connectors.missing(p, projects.ConnectorConfig("upload", "upload")) == []


def test_repo_parsing_auth_and_redaction():
    assert connectors.parse_repo("acme/web develop", "github", "") == ("https://github.com/acme/web.git", "develop")
    assert connectors.parse_repo("https://gitlab.example.com/g/p.git", "gitlab", "")[1] == "main"
    url = connectors.auth_url("github", "https://github.com/acme/web.git", "s3cr3t/tok")
    assert url.startswith("https://x-access-token:s3cr3t%2Ftok@github.com/")
    assert "s3cr3t" not in connectors.redact(f"fatal: could not read {url}")
    assert connectors.auth_url("gitlab", "git@gitlab.com:g/p.git", "t") == "git@gitlab.com:g/p.git"


def test_legacy_knowledge_fields_become_connectors():
    k = projects.KnowledgeSources(atlassian_url="https://x.atlassian.net", atlassian_email="a@x", jira_jql=["project = A"],
                                  repos=[projects.RepoSource("https://bitbucket.org/w/r.git", "qa")], bitbucket_username="u")
    p = projects.Project(slug="old", name="Old", knowledge=k)
    conns = {c.type: c for c in p.connectors_of()}
    assert conns["jira"].settings["queries"] == ["project = A"]
    assert conns["bitbucket"].settings["repos"] == ["https://bitbucket.org/w/r.git qa"]


# ── Learned knowledge (fake store: no embeddings needed) ──────────────────────

class _FakeCol:
    def __init__(self):
        self.docs: dict[str, tuple[str, dict]] = {}

    def get(self, ids=None, where=None, include=None):
        items = [(i, *self.docs[i]) for i in (ids or self.docs) if i in self.docs]
        if where:
            items = [x for x in items if all(x[2].get(k) == v for k, v in where.items())]
        return {"ids": [x[0] for x in items], "documents": [x[1] for x in items], "metadatas": [x[2] for x in items]}

    def update(self, ids, metadatas):
        for i, m in zip(ids, metadatas, strict=False):
            self.docs[i] = (self.docs[i][0], m)


class _FakeStore:
    def __init__(self):
        self.col = _FakeCol()

    def _get_collection(self):
        return self.col

    async def add(self, doc_id, text, metadata=None):
        self.col.docs[doc_id] = (text, dict(metadata or {}))


@pytest.fixture
def store(monkeypatch):
    s = _FakeStore()
    s.col.docs["confluence:1"] = ("Workers need two references.", {"source": "confluence", "title": "Onboarding"})
    s.col.docs["jira:ABC-1"] = ("ABC-1 v1: references", {"source": "jira", "jira_key": "ABC-1"})
    monkeypatch.setattr(learned, "_store", lambda: s)
    return s


def test_drift_app_is_right_supersedes_old_knowledge(store):
    qid = learned.propose("drift", "Onboarding references", "Workers now need one reference.", env="qa",
                          affects_doc_id="confluence:1", affects_text="Workers need two references.", jira_keys=["ABC-1"])
    card = approvals.answer(qid, 1)
    assert learned.apply(card).startswith("added learned:")
    new_id = next(i for i in store.col.docs if i.startswith("learned:"))
    meta = store.col.docs[new_id][1]
    assert meta["source"] == "learned" and meta["supersedes"] == "confluence:1" and meta["approved_by"]
    assert store.col.docs["confluence:1"][1]["superseded_by"] == new_id     # history kept, no longer retrieved


def test_drift_app_is_wrong_queues_a_bug_draft(store):
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "functional", "case")
    qid = learned.propose("drift", "X", "Y", task_id=task.id, item_id=item.id,
                          extra={"bug_spec": {"target": item.id, "criteria": ["c"]}})
    out = learned.apply(approvals.answer(qid, 2))
    assert "bug draft queued" in out
    assert any(i.agent_type == "bug_reporter" for i in board.list_items(task.id))


def test_rejected_proposal_is_not_raised_again(store):
    qid = learned.propose("new", "Screen map", "pages…", dedupe_key="screenmap:qa")
    learned.apply(approvals.answer(qid, 2))
    assert learned.propose("new", "Screen map", "pages…", dedupe_key="screenmap:qa") is None


def test_stale_knowledge_is_flagged_when_its_ticket_changes(store):
    qid = learned.propose("new", "Fact from ABC-1", "text", jira_keys=["ABC-1"])
    learned.apply(approvals.answer(qid, 1))
    assert learned.check_stale() == []
    store.col.docs["jira:ABC-1"] = ("ABC-1 v2: one reference now", {"source": "jira", "jira_key": "ABC-1"})
    raised = learned.check_stale()
    assert len(raised) == 1 and approvals.get(raised[0]).payload["proposal"] == "stale"
    assert learned.check_stale() == raised          # deduped while open
    out = learned.apply(approvals.answer(raised[0], 3))
    assert out == "retired"


# ── Regression suite and flaky handling ───────────────────────────────────────

def test_suite_records_and_quarantines():
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "functional", "TC1", {"case": {"title": "Login", "criteria": ["ok"]}})
    case = suite.add_from_item(item.id)
    assert suite.add_from_item(item.id).id == case.id         # no duplicates
    for _ in range(suite.FLAKY_LIMIT):
        suite.record(case.id, "passed", flaky=True)
    assert suite.get(case.id).quarantined
    assert suite.list_cases(include_quarantined=False) == []
    suite.set_quarantine(case.id, False)
    assert not suite.get(case.id).quarantined and suite.get(case.id).flaky == 0


async def test_failed_suite_case_is_rerun_and_marked_flaky(monkeypatch):
    calls = {"n": 0}

    class FlakyFunctional(QaAgent):
        name = "functional"
        reviewable = False

        async def run(self, ctx):
            calls["n"] += 1
            verdict = "failed" if calls["n"] == 1 else "passed"
            ref = ctx.evidence.text("page", "x")
            ctx.evidence.record("c", verdict, [ref], method="deterministic")
            return AgentResult(verdict=verdict)

    registry.register(FlakyFunctional)
    monkeypatch.setattr(registry, "load_builtin", lambda: None)
    task = board.create_task("t", "qa")
    seed = board.add_item(task.id, "api", "seed", {"case": {"title": "Login", "criteria": ["ok"]}})
    sid = suite.add_from_item(seed.id).id
    board.move(seed.id, "done", "test", verdict="passed")
    item = board.add_item(task.id, "functional", "S1 Login", {"case": {"title": "Login"}, "suite_id": sid})
    await dispatcher.dispatch_once()
    assert calls["n"] == 2
    first = board.get_item(item.id)
    assert first.verdict == "unverified" and "flaky" in first.reason
    assert suite.get(sid).flaky == 1 and suite.get(sid).last_verdict == "flaky"


# ── Schedules ─────────────────────────────────────────────────────────────────

def test_schedules_due_and_tick():
    s = schedules.save({"name": "Nightly", "kind": "regression", "env": "qa", "daily_at": "02:00"})
    at = dt.datetime(2026, 12, 16, 2, 5)
    assert s.due(at)
    created = schedules.tick(at)
    assert len(created) == 1 and board.get_task(created[0]).title.startswith("Scheduled regression")
    assert schedules.tick(at + dt.timedelta(minutes=30)) == []              # not twice in one day
    with pytest.raises(ValueError):
        schedules.save({"name": "x", "kind": "run", "env": "qa", "every_minutes": 5})
    from oapw.team.envs import EnvError
    with pytest.raises(EnvError):
        schedules.save({"name": "x", "kind": "run", "env": "prod", "daily_at": "01:00"})


def test_weekday_only_schedule_skips_weekends():
    s = schedules.save({"name": "Smoke", "kind": "run", "env": "qa", "every_minutes": 60, "weekdays_only": True,
                        "types": ["smoke"]})
    assert not s.due(dt.datetime(2026, 12, 19, 10, 0))   # Saturday
    assert s.due(dt.datetime(2026, 12, 21, 10, 0))       # Monday


# ── Insights ──────────────────────────────────────────────────────────────────

def test_readiness_and_traceability():
    from oapw.team import insights
    t = board.create_task("ABC-9", "qa", source="jira", source_ref="ABC-9")
    for verdict in ("passed", "passed", "failed"):
        it = board.add_item(t.id, "functional", f"case {verdict}", {"case": {"title": f"case {verdict}"}})
        board.move(it.id, "done", "test", verdict=verdict)
    r = insights.readiness()[0]
    assert r["env"] == "qa" and r["failed"] == 1 and r["call"] in ("at risk", "not ready")
    tr = insights.traceability()[0]
    assert tr["story"] == "ABC-9" and tr["envs"]["qa"]["failed"] == 1
    m = insights.metrics()
    assert any(a["agent"] == "functional" for a in m["agents"])


# ── Bug filing ────────────────────────────────────────────────────────────────

def test_bug_filing_needs_config_and_sends_adf(monkeypatch, tmp_path):
    from oapw.team import jira_file
    p = projects.current()
    with pytest.raises(jira_file.FilingError, match="no Jira connector"):
        jira_file.file_bug(p, {"summary": "s", "description": "d"})

    p.knowledge.connectors = [projects.ConnectorConfig("jira", "jira", settings={"site_url": "https://x.atlassian.net", "email": "a@x"})]
    p.bugs.project_key = "QA"
    monkeypatch.setattr(jira_file, "connector_secret", lambda slug, conn, key: "tok")
    sent = {}

    class FakeClient:
        def __init__(self, **kw):
            sent["headers"] = kw["headers"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, path, json=None, headers=None, files=None):
            sent.setdefault("calls", []).append((path, json, files))

            class R:
                status_code = 201

                @staticmethod
                def json():
                    return {"key": "QA-7"}
            return R()

    monkeypatch.setattr(jira_file.httpx, "Client", FakeClient)
    shot = tmp_path / "s.png"
    shot.write_bytes(b"png")
    key = jira_file.file_bug(p, {"summary": "Login fails", "description": "Step 1\nStep 2\n\nExpected: ok", "files": [str(shot)]})
    assert key == "QA-7"
    path, body, _ = sent["calls"][0]
    assert path == "/rest/api/3/issue" and body["fields"]["project"]["key"] == "QA"
    assert body["fields"]["description"]["type"] == "doc" and len(body["fields"]["description"]["content"]) == 2
    assert sent["calls"][1][0] == "/rest/api/3/issue/QA-7/attachments"
    assert sent["headers"]["Authorization"].startswith("Basic ")


# ── Roles, users and sign-in settings ─────────────────────────────────────────

def test_roles_and_login_settings_roundtrip_and_validate():
    p = projects.get("acme")
    p.roles = [projects.Role("admin", "manages everything", can_access=["/admin"], landing_path="/dashboard")]
    p.personas = [projects.Persona("qa-admin", "qa", "a@x", role="admin"),
                  projects.Persona("qa-auditor", "qa", "b@x", role="auditor", enabled=False)]
    p.login = projects.LoginConfig(login_path="/signin", success_text="Sign out")
    p.environments["qa"].login_url = "https://login.qa.acme.test/start"
    projects.save(p)
    again = projects.get("acme")
    assert again.role("ADMIN").landing_path == "/dashboard"
    assert again.role_names == ["admin", "auditor"]                 # undeclared persona roles still listed
    assert again.persona_for("qa", "admin").name == "qa-admin"
    assert again.persona_for("qa", "auditor") is None               # disabled users are not used
    assert again.login.success_text == "Sign out" and again.environments["qa"].login_url.endswith("/start")

    again.personas.append(projects.Persona("qa-admin", "qa", "c@x", role="admin"))
    with pytest.raises(projects.ProjectError, match="unique"):
        again.validate()
    again.personas.pop()
    again.roles.append(projects.Role("Admin"))
    with pytest.raises(projects.ProjectError, match="unique name"):
        again.validate()


def test_sign_in_starts_at_the_most_specific_url():
    from oapw.team.agents.common import login_start_url
    from oapw.team.envs import EnvProfile
    persona = projects.Persona("qa-admin", "qa", "a@x", role="admin")
    env = EnvProfile("qa", {"web": "https://qa.acme.test", "sso": "https://sso.qa.acme.test"}, web_key="web")
    assert login_start_url(env, persona, projects.LoginConfig()) == "https://qa.acme.test"
    assert login_start_url(env, persona, projects.LoginConfig(login_path="/signin")) == "https://qa.acme.test/signin"
    persona.login_service = "sso"
    assert login_start_url(env, persona, projects.LoginConfig()) == "https://sso.qa.acme.test"
    env2 = EnvProfile("qa", env.services, web_key="web", login_url="https://login.acme.test/qa")
    assert login_start_url(env2, persona, projects.LoginConfig(login_path="/signin")) == "https://login.acme.test/qa"


def test_persona_choice_never_falls_back_to_another_role():
    from oapw.team.agents.common import pick_persona
    p = projects.get("acme")
    p.personas = [projects.Persona("qa-admin", "qa", "a@x", role="admin"),
                  projects.Persona("qa-worker", "qa", "w@x", role="worker")]
    assert pick_persona(p, "qa", "worker").name == "qa-worker"
    assert pick_persona(p, "qa", "Administrator").name == "qa-admin"      # role named inside longer text
    assert pick_persona(p, "qa", "auditor") is None
    assert pick_persona(p, "qa").name == "qa-admin"


def test_jira_resync_only_fetches_what_changed():
    conn = projects.ConnectorConfig("jira", "jira")
    assert connectors.jira_since(conn) == ""                                    # never synced: everything
    conn.last_sync, conn.last_status = "2026-12-10T09:00:00", "ok: 7427 added"
    assert connectors.jira_since(conn) == "2026-12-09"                          # one day of overlap
    assert connectors.jira_since(conn, full=True) == ""
    conn.last_status = "incomplete: ok: 10 added, 2 errors; baseline kept at 2026-12-10T09:00:00"
    assert connectors.jira_since(conn) == "2026-12-09"                          # baseline is the last complete sync
    assert connectors.incremental_jql("project = ABC ORDER BY updated DESC", "2026-12-09") == \
        '(project = ABC) AND updated >= "2026-12-09" ORDER BY updated DESC'
    assert connectors.incremental_jql("project = ABC", "") == "project = ABC"


async def test_incomplete_jira_sync_keeps_incremental_baseline(monkeypatch):
    from oapw.knowledge import service
    p = projects.current()
    conn = projects.ConnectorConfig("jira", "jira", settings={"queries": ["project = FN"]})
    conn.last_sync, conn.last_status = "2026-12-10T09:00:00", "ok: 7427 added"
    p.knowledge.connectors = [conn]
    projects.save(p)
    projects.activate("acme")

    summaries = iter([
        {"added": 1500, "errors": 1, "complete": False},   # disconnected partway
        {"added": 111, "errors": 0, "complete": True},     # incremental retry lands
    ])

    async def fake_sync(project, conn_, log, full=False):
        return next(summaries)

    monkeypatch.setattr(connectors, "sync", fake_sync)

    await service.sync_connectors(["jira"], lambda m: None)
    saved = projects.get("acme").knowledge.connectors[0]
    assert saved.last_sync == "2026-12-10T09:00:00"        # baseline not advanced
    assert saved.last_status.startswith("incomplete:")
    assert connectors.jira_since(saved) == "2026-12-09"    # retry stays incremental

    await service.sync_connectors(["jira"], lambda m: None)
    saved = projects.get("acme").knowledge.connectors[0]
    assert saved.last_sync != "2026-12-10T09:00:00"        # complete run advances it
    assert saved.last_status == "ok: 111 added"
