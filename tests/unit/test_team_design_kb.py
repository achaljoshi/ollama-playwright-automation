"""Test design from the whole knowledge base: the code index, tagged sources, conditions, where each case
comes from, and the test data each case needs (generated, set up, known, or asked for)."""

from __future__ import annotations

from fastapi.testclient import TestClient
from oapw import project as projects
from oapw.enterprise import code_parser as cp
from oapw.enterprise.code_ingest import CodeIngestor
from oapw.knowledge.rag import KnowledgeSnippet
from oapw.knowledge.vector_store import SearchResult
from oapw.team import board, case_data, design_sources, dispatcher, llm, report, service
from oapw.team.agents.models import (
    ConditionList,
    CriterionJudgment,
    Readiness,
    ReviewJudgment,
    TestCase,
    TestDesign,
)

from tests.unit.test_team_agents import (  # noqa: F401  (fixtures: fake app, project, home)
    acme,
    app_url,
    home,
)

# ── The code index ────────────────────────────────────────────────────────────


def _long_component(n: int = 300) -> str:
    body = "\n".join(f"  const v{i} = {i};" for i in range(n))
    return ("import React from 'react';\n\nexport const Notes = () => {\n" + body
            + "\n  if (!name) throw new Error('Name is required');"
            + "\n  return <div dangerouslySetInnerHTML={{ __html: legal.htmlBody }} />;\n};\n")


def test_long_functions_are_split_into_parts_not_cut_off():
    src = _long_component()
    chunks = cp.parse_file(src, "web", "", "src/Notes.tsx")
    parts = [c for c in chunks if c.name == "Notes"]
    assert len(parts) > 3 and parts[0].id.endswith("#Notes()") and parts[1].id.endswith("#Notes()@2")
    assert parts[0].chunk_type == "component"                   # found in the syntax tree
    assert "dangerouslySetInnerHTML" in parts[-1].text           # the end of the component is indexed too
    assert all(a.line_end < b.line_start for a, b in zip(parts, parts[1:], strict=False))
    rules = next(c for c in chunks if c.chunk_type == "rules")
    line = next(n for n, text in enumerate(src.splitlines(), 1) if "dangerously" in text)
    assert f"L{line}: return <div dangerouslySetInnerHTML" in rules.text and "Name is required" in rules.text
    assert rules.line_start > 0


def test_csharp_rules_capture_validation_errors_and_authorization():
    src = '''namespace Acme.Api {
[Authorize(Roles = "Admin")]
public class ProjectsController : ControllerBase {
    [HttpPut("{id}/Note")]
    public IActionResult SaveNote(int id, NoteDto dto) {
        if (dto == null) return BadRequest("missing");
        return Ok();
    }
}
public class NoteValidator : AbstractValidator<NoteDto> {
    public NoteValidator() {
        RuleFor(x => x.Text)
            .NotEmpty()
            .MaximumLength(4000)
            .WithMessage("Text is too long");
    }
}
}'''
    rules = next(c for c in cp.parse_file(src, "api", "", "Projects.cs") if c.chunk_type == "rules").text
    for expect in ('[Authorize(Roles = "Admin")]', '[HttpPut("{id}/Note")]', ".MaximumLength(4000)",
                   'WithMessage("Text is too long")', 'BadRequest("missing")'):
        assert expect in rules


def test_a_new_parser_version_reindexes_each_repo_once():
    assert CodeIngestor._last_sha_key(None, "web").endswith(f":p{cp.PARSER_VERSION}")  # type: ignore[arg-type]


# ── Test data ─────────────────────────────────────────────────────────────────

def test_generated_inputs_are_exact_and_harmless():
    assert len(case_data.generate("length:51", "qa-t1", "name") or "") == 51
    assert case_data.generate("length:3", "qa-t1") == "aaa"
    assert "@" not in (case_data.generate("invalid_email", "qa-t1", "x") or "")
    xss = case_data.generate("xss", "qa-t1") or ""
    assert xss.startswith("qa-t1") and "onerror" in xss and case_data.XSS_FLAG in xss
    assert case_data.generate("number:5..9", "qa-t1", "n") in {"5", "6", "7", "8", "9"}
    assert case_data.generate("uuid", "t", "a") == case_data.generate("uuid", "t", "a")       # stable per seed
    assert case_data.generate("no-such-rule", "t") is None


def test_existing_records_come_from_setup_or_known_data_never_from_the_model():
    case = TestCase(title="x", data=[
        {"name": "Project ID", "kind": "existing", "about": "a project", "value": "999"},   # an invented id
        {"name": "customer_id", "kind": "existing"},
        {"name": "job_id", "kind": "existing", "about": "an open job"},
        {"name": "title", "kind": "input", "rule": "length:5"},
        {"name": "note", "kind": "input", "value": "hello"},
    ])
    out = case_data.resolve(case, env="qa", setup={"customer_id": "c-1", "run": "qa-x"},
                            known={"project_id": ("p-7", "a project with notes")}, run_tag="qa-t9")
    got = {d.name: (d.value, d.source) for d in out.data}
    assert got["project_id"] == ("p-7", "saved") and got["customer_id"] == ("c-1", "setup")
    assert got["job_id"] == ("", "missing") and got["note"] == ("hello", "designer")
    assert got["title"][1] == "generated" and len(got["title"][0]) == 5
    assert [d.name for d in case_data.missing(out)] == ["job_id"]
    assert "job_id (an open job)" in case_data.needs_note(case_data.missing(out), "qa")

    # A value saved later fills the gap; a generated input keeps the value the design gave it.
    again = case_data.resolve(out, env="qa", known={"job_id": ("j-3", "")}, run_tag="another-tag")
    values = {d.name: d.value for d in again.data}
    assert values["job_id"] == "j-3" and values["title"] == got["title"][0]


def test_values_are_filled_into_steps_and_api_calls():
    case = TestCase(title="Note of {{project_id}}", type="api", steps=["Open project {{ project_id }}"],
                    api={"method": "PUT", "path": "/api/projects/{{project_id}}/note", "body": {"text": "{{note}}"}},
                    data=[{"name": "project_id", "kind": "existing"}, {"name": "note", "rule": "html"}])
    filled = case_data.apply(case_data.resolve(case, env="qa", known={"project_id": ("p-7", "")}, run_tag="qa-t1"))
    assert filled.api is not None and filled.api.path == "/api/projects/p-7/note"
    assert isinstance(filled.api.body, dict) and "<b>qa-t1</b>" in filled.api.body["text"]
    assert filled.steps == ["Open project p-7"] and filled.title == "Note of p-7"
    assert "project_id = p-7" in case_data.describe(filled)


def test_known_test_data_is_saved_per_environment(acme):  # noqa: F811
    p = projects.get("acme")
    p.remember("qa", "Project ID", "p-7", "a project with notes")
    p.remember("stg", "project_id", "p-99")
    projects.save(projects.Project.from_dict("acme", p.to_dict()))
    again = projects.get("acme")
    assert again.known_for("qa") == {"project_id": ("p-7", "a project with notes")}
    assert again.known_for("stg")["project_id"][0] == "p-99" and again.known_for("rc") == {}


# ── Sources ───────────────────────────────────────────────────────────────────

class _Store:
    def __init__(self, docs):
        self.docs = docs

    def fetch(self, where, limit=20):
        def ok(meta, w):
            return all(ok(meta, x) for x in w["$and"]) if "$and" in w else all(meta.get(k) == v for k, v in w.items())
        return [SearchResult(id=i, text=t, metadata=m, distance=0.0) for i, t, m in self.docs if ok(m, where)][:limit]


class _Rag:
    def __init__(self, store):
        self.store = store

    def _get_store(self):
        return self.store


class _Ctx:
    def __init__(self, docs):
        self.rag = _Rag(_Store(docs))
        self.kb_used: list[str] = []

    async def kb_snippets(self, query, top_k=None, source=None, where=None):
        out = [KnowledgeSnippet(id=i, text=t, source=m["source"], title=m.get("title", i), url=m.get("url", ""),
                                score=0.5, metadata=m)
               for i, t, m in self.rag.store.docs
               if (not source or m["source"] == source) and all(m.get(k) == v for k, v in (where or {}).items())]
        return out[:top_k]


DOCS = [
    ("jira:ABC-1", "The story itself", {"source": "jira", "jira_key": "ABC-1", "title": "JIRA ABC-1: note"}),
    ("jira:ABC-2", "Portal note fix", {"source": "jira", "jira_key": "ABC-2", "title": "JIRA ABC-2: portal note",
                                          "url": "https://jira.example.com/browse/ABC-2", "issue_type": "Story"}),
    ("jira:ABC-3", "Note text lost on save", {"source": "jira", "jira_key": "ABC-3", "title": "JIRA ABC-3: lost text",
                                                 "issue_type": "Bug"}),
    ("code:web:src/Notes.tsx#__rules__", "# web/src/Notes.tsx — rules\n\nL40: dangerouslySetInnerHTML={{ __html: body }}",
     {"source": "code", "repo_name": "web", "file_path": "src/Notes.tsx", "chunk_type": "rules",
      "line_start": "40", "line_end": "40"}),
    ("code:web:src/Notes.tsx#Notes@2", "# web/src/Notes.tsx → Notes\n\n  if (!note) throw new Error('Note missing');",
     {"source": "code", "repo_name": "web", "file_path": "src/Notes.tsx", "chunk_type": "component", "name": "Notes",
      "line_start": "30", "line_end": "60"}),
    ("code:web:README.md#L1", "# readme", {"source": "code", "repo_name": "web", "file_path": "README.md",
                                          "chunk_type": "function"}),
    ("conf:1", "Notes are kept for a year", {"source": "confluence", "title": "Note retention",
                                                "url": "https://wiki.example.com/1"}),
]


async def test_sources_include_what_the_story_names_and_are_tagged_by_kind():
    ticket = "Notes.tsx renders note unsanitised. Evidence web/src/Notes.tsx:40-42. See also ABC-2."
    sources = await design_sources.gather(_Ctx(DOCS), "note", ticket, "ABC-1: note XSS", ["functional"])
    assert {s.ref for s in sources if s.kind == "jira"} == {"ABC-2", "ABC-3"}       # not the story itself
    assert next(s for s in sources if s.ref == "ABC-2").why == "named in the story"
    code = [s for s in sources if s.kind == "code"]
    assert {s.ref for s in code} >= {"web/src/Notes.tsx:L40-40", "web/src/Notes.tsx:L30-60"}
    assert "Rules in this code:\nL30: if (!note) throw" in next(s for s in code if s.ref.endswith("L30-60")).text
    assert sorted(s.tag for s in sources) == ["CODE-1", "CODE-2", "CODE-3", "CONF-1", "JIRA-1", "JIRA-2"]
    text = design_sources.render(sources)
    assert "[CODE-1] Code: web/src/Notes.tsx" in text and "[CONF-1] Confluence: Note retention" in text

    story = design_sources.story_source("ABC-1: note XSS", ticket)
    cited = design_sources.cite(["story", "[CONF-1]", "CODE-9", "JIRA-1", "JIRA-1"], sources, story)
    assert [c["tag"] for c in cited] == ["STORY", "CONF-1", "JIRA-1"]                 # unknown tags dropped
    assert cited[0]["kind"] == "story" and cited[0]["ref"] == "ABC-1"


# ── The designer end to end (fake model, fake app) ───────────────────────────

def _fake_model(monkeypatch, design: TestDesign, conditions: ConditionList):
    seen: list[str] = []

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        seen.append(schema.__name__)
        if schema is Readiness:
            return Readiness(ready=True, focus="workers list", test_types=["api"])
        if schema is ConditionList:
            assert "[STORY]" in prompt
            return conditions
        if schema is TestDesign:
            assert "C1 [happy path, high] An admin can list workers" in prompt and "length:N" in prompt
            return design
        if schema is ReviewJudgment:
            return ReviewJudgment(verdict="passed", confidence=0.9)
        if schema is CriterionJudgment:
            return CriterionJudgment(verdict="passed", confidence=0.9, explanation="ok")
        raise AssertionError(schema)

    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    return seen


async def test_cases_carry_sources_and_wait_for_missing_test_data(acme, monkeypatch):  # noqa: F811
    conditions = ConditionList(conditions=[
        {"id": "1", "category": "happy path", "priority": "high", "text": "An admin can list workers", "sources": ["STORY"]},
        {"id": "2", "category": "permission", "text": "Anonymous callers are refused", "sources": ["STORY", "CODE-7"]},
        {"id": "3", "category": "validation", "text": "Unknown lists return 404", "sources": []},
    ])
    design = TestDesign(summary="workers", cases=[
        {"title": "Admin lists {{list_name}}", "type": "api", "role": "admin", "conditions": ["1"], "sources": ["JIRA-4"],
         "api": {"method": "GET", "path": "/api/{{list_name}}", "expected_status": 200, "expect_fields": ["id"]},
         "data": [{"name": "list_name", "kind": "existing", "about": "the list an admin can read"}]},
    ])
    seen = _fake_model(monkeypatch, design, conditions)
    task = service.create_task("ABC-5: list workers", "qa", ["api"])
    await dispatcher.dispatch_once()
    assert seen.count("ConditionList") == 1 and seen.count("TestDesign") == 1

    designer = next(i for i in board.list_items(task.id) if i.agent_type == "test_designer")
    data = designer.result["data"]
    assert [c["id"] for c in data["conditions"]] == ["C1", "C2", "C3"]
    assert [s["tag"] for s in data["conditions"][1]["sources"]] == ["STORY"]            # CODE-7 does not exist
    assert data["uncovered"] == ["C2", "C3"] and data["missing_data"][0]["name"] == "list_name"
    case = data["cases"][0]
    assert case["conditions"] == ["C1"] and [s["tag"] for s in case["sources"]] == ["STORY"]
    assert "needs test data: list_name" in designer.result["summary"]

    api = next(i for i in board.list_items(task.id) if i.agent_type == "api")
    assert api.verdict == "unverified" and "not run: needs test data list_name" in api.result["summary"]
    rec = report.test_record(task.id)
    assert rec["missing_data"] == [{"name": "list_name", "about": "the list an admin can read", "cases": ["TC1"]}]
    assert rec["cases"][0]["why"].startswith("not run: needs test data list_name")
    assert rec["cases"][0]["sources"][0]["kind"] == "story" and rec["conditions"][0]["covered_by"] == ["TC1"]
    assert "## Test data needed" in report.test_record_markdown(rec)

    # The owner types the value on the run page: it is kept for qa and the waiting case runs again.
    from oapw.web.app import create_app
    app = create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False, manage_system=False, auth=False)
    monkeypatch.setattr(app.state.helpers, "start_dispatch", lambda **k: {})
    client = TestClient(app)
    client.headers["X-OAPW-Token"] = app.state.token
    r = client.post(f"/api/tasks/{task.id}/test-data", json={"values": {"list_name": "workers"}})
    assert r.status_code == 200, r.text
    assert r.json() == {"saved": ["list_name"], "env": "qa", "requeued": [api.id]}
    assert projects.get("acme").known_for("qa")["list_name"] == ("workers", "the list an admin can read")
    await dispatcher.dispatch_once()
    api = board.get_item(api.id)
    assert api is not None and api.verdict == "passed", api.reason
    assert report.test_record(task.id)["cases"][0]["data"][0] == {
        "name": "list_name", "about": "the list an admin can read", "kind": "existing", "rule": "", "value": "workers",
        "source": "saved"}
    assert client.get("/api/testdata").json()["known"][0]["values"] == {"qa": "workers"}


async def test_design_falls_back_to_the_sources_when_conditions_fail(acme, monkeypatch):  # noqa: F811
    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is Readiness:
            return Readiness(ready=True, focus="health", test_types=["api"])
        if schema is ConditionList:
            raise RuntimeError("model returned nonsense")
        if schema is TestDesign:
            assert "Knowledge base (each source starts with its tag" in prompt
            return TestDesign(cases=[{"title": "Health", "type": "api", "api": {"path": "/health"}}])
        if schema is ReviewJudgment:
            return ReviewJudgment(verdict="passed", confidence=0.9)
        return CriterionJudgment(verdict="passed", confidence=0.9, explanation="ok")

    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    task = service.create_task("health", "qa", ["api"])
    await dispatcher.dispatch_once()
    designer = next(i for i in board.list_items(task.id) if i.agent_type == "test_designer")
    assert designer.verdict == "passed" and designer.result["data"]["conditions"] == []
    assert len(designer.result["data"]["cases"]) == 1


async def test_the_xss_marker_reports_a_payload_that_runs_and_stays_quiet_when_escaped():
    from playwright.async_api import async_playwright
    payload = case_data.generate("xss", "qa-t1") or ""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            hits: list[int] = []
            await page.expose_function(case_data.XSS_BINDING, lambda: hits.append(1))
            await page.set_content(f"<div id=safe></div><div id=unsafe>{payload}</div>")   # rendered as HTML: runs
            await page.wait_for_timeout(300)
            assert hits and await page.evaluate(f"() => window.{case_data.XSS_FLAG} === 1")
            hits.clear()
            page2 = await browser.new_page()
            await page2.expose_function(case_data.XSS_BINDING, lambda: hits.append(1))
            await page2.set_content("<div id=safe></div>")
            await page2.evaluate("p => { document.getElementById('safe').textContent = p }", payload)   # escaped
            await page2.wait_for_timeout(300)
            assert not hits and not await page2.evaluate(f"() => window.{case_data.XSS_FLAG} === 1")
        finally:
            await browser.close()
