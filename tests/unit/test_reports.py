"""R3 — reports from the run: test-evidence / defect-evidence data assembly, the
Jira-ready sanitizer and the banned-term scan, and the evidence-pack plan.

The builders are pure given plain dicts (the flow/dashboard pattern), so these
tests pin the honesty rules without a database: missing records are labelled
"not recorded", never invented; the scan must catch a deliberately contaminated
sample and must leave legitimate QA text (case IDs, API paths, the pentest
finding "W3") alone.
"""

from __future__ import annotations

import json

import pytest
from oapw.team import reports


# ── Fabricated run data ───────────────────────────────────────────────────────

def task(**kw):
    base = {"id": "T10", "title": "ABC-5185", "source_ref": "ABC-5185", "env": "qa",
            "status": "failed", "created_at": "2026-12-18T10:00:00", "plan": {}}
    base.update(kw)
    return base


def item(iid, agent="functional", stage="done", verdict="passed", evidence_dir="", **kw):
    base = {"id": iid, "agent": agent, "title": f"job {iid}", "stage": stage, "verdict": verdict,
            "reason": "", "summary": "", "criteria": [], "outdated": "", "case": None,
            "evidence_dir_abs": evidence_dir, "evidence_base": ""}
    base.update(kw)
    return base


def summary(items=(), cards=(), **tkw):
    return {"task": task(**tkw), "items": list(items), "cards": list(cards),
            "counts": {"passed": 0, "failed": 0, "unverified": 0, "open": 0, "blocked": 0},
            "events": []}


def record(cases=(), others=(), note=""):
    return {"cases": list(cases), "other_checks": list(others), "design_note": note}


def case(cid, result, runs=(), **kw):
    base = {"id": cid, "title": f"case {cid}", "type": "functional", "role": "",
            "preconditions": "", "steps": ["open the portal"], "expected": ["it works"],
            "result": result, "why": "", "runs": list(runs)}
    base.update(kw)
    return base


def run(iid, verdict="passed", checks=(), stage="done"):
    return {"item": iid, "agent": "functional", "stage": stage, "verdict": verdict,
            "summary": "", "attempts": 1, "finished_at": "", "recordings": {},
            "checks": list(checks)}


def check(criterion, verdict="passed", explanation="", evidence=()):
    return {"criterion": criterion, "verdict": verdict, "explanation": explanation,
            "method": "deterministic", "evidence": [{"ref": r, "url": "", "kind": "image"} for r in evidence]}


# ── Verdict derivation ────────────────────────────────────────────────────────

def test_verdict_labels():
    assert reports.derive_verdict([], [])["label"] == "Not recorded"
    assert reports.derive_verdict([case("TC1", "passed")], [])["label"] == "PASS"
    assert reports.derive_verdict([case("TC1", "failed")], [])["label"] == "FAIL"
    assert reports.derive_verdict([case("TC1", "passed"), case("TC2", "unverified")], [])["label"] == "PARTIAL"
    assert reports.derive_verdict([case("TC1", "passed"), case("TC2", "not run")], [])["label"] == "PARTIAL"
    assert reports.derive_verdict([case("TC1", "unverified")], [])["label"] == "UNVERIFIED"


# ── Test-evidence assembly ────────────────────────────────────────────────────

def test_case_view_shots_in_step_order_and_expected_actual(tmp_path):
    ev = tmp_path / "W44" / "a1"
    (ev / "shots").mkdir(parents=True)
    for name in ("02_second.png", "01_first.png", "10_last.png"):
        (ev / "shots" / name).write_bytes(b"png")
    (ev / "evidence.json").write_text(json.dumps({"criteria": [
        {"criterion": "form shown", "expected": "3 forms", "actual": "3 forms"}]}))
    s = summary(items=[item("W44", evidence_dir=str(ev))])
    rec = record(cases=[case("TC5", "passed", runs=[run("W44", checks=[
        check("form shown", evidence=["shots/01_first.png"])])])])
    data = reports.build_test_report(s, rec, None, None, [])
    c = data["cases"][0]
    assert [sh["caption"] for sh in c["shots"]] == ["first", "second", "last"]   # step order = file order
    assert c["checks"][0]["expected"] == "3 forms" and c["checks"][0]["actual"] == "3 forms"
    assert data["verdict"]["label"] == "PASS"
    assert data["screenshots"] == 3


def test_design_only_run_labels_cases_not_recorded():
    """T68 shape: a design saved in the app, execution recorded only as other checks."""
    design = {"story": "ABC-4802", "title": "source maps", "saved": "20261222",
              "cases": [{"id": "TC1", "title": "build config", "steps": ["grep the repo"],
                         "criteria": ["no maps"]}]}
    s = summary(items=[item("W928", agent="exploratory", verdict="unverified")],
                id="T68", title="ABC-4802", source_ref="ABC-4802")
    rec = record(others=[{"item": "W928", "agent": "exploratory", "stage": "done",
                          "verdict": "unverified", "summary": "ran the charter", "checks": []}])
    data = reports.build_test_report(s, rec, None, design, [])
    assert data["cases"][0]["designed_only"] is True
    assert data["cases"][0]["result"] == "not recorded"
    assert any("no execution of them is recorded" in g for g in data["gaps"])
    assert data["verdict"]["label"] == "UNVERIFIED"      # from the other recorded check


def test_empty_run_reports_nothing_recorded():
    data = reports.build_test_report(summary(), record(), None, None, [])
    assert data["verdict"]["label"] == "Not recorded"
    assert any("No test cases or checks are recorded" in g for g in data["gaps"])


# ── Defect assembly ───────────────────────────────────────────────────────────

DESCRIPTION = """Environment: qa
Signed in as: test-worker-1
Preconditions: Worker has an unsigned form.
Steps to reproduce:
1. Sign in as the worker.
2. Click Complete Registration without signing.
Expected: Acceptance cannot be completed while an unsigned form remains
Actual: Welcome aboard shown; the form is still unsigned.
Severity (suggested): High
Found by the QA Agent Team (Claude Code) in run T10, item W60."""


def test_parse_defect_description_bug_reporter_shape():
    p = reports.parse_defect_description(DESCRIPTION)
    assert p["preconditions"] == "Worker has an unsigned form."
    assert p["context"] == ["Signed in as: test-worker-1"]
    assert p["steps"] == ["Sign in as the worker.", "Click Complete Registration without signing."]
    assert p["expected"].startswith("Acceptance cannot be completed")
    assert p["actual"].startswith("Welcome aboard shown")
    assert "Found by" not in p["actual"] and "Severity" not in p["actual"]
    assert p["severity"] == "High"
    assert "Found by" in p["details"]


def test_parse_defect_description_fallback_keeps_everything():
    p = reports.parse_defect_description("Something broke in an unstructured way.")
    assert p["steps"] == [] and p["details"] == "Something broke in an unstructured way."


def test_build_defect_report_from_card(tmp_path):
    shot = tmp_path / "02_proof.png"
    shot.write_bytes(b"png")
    card = {"id": "Q4", "kind": "bug_draft", "title": "fallback title", "status": "open",
            "asked_at": "2026-12-18T14:24:45", "body": DESCRIPTION,
            "payload": {"summary": "Acceptance completes with unsigned forms",
                        "description": DESCRIPTION, "files": [str(shot), str(tmp_path / "gone.png")],
                        "env": "qa", "criterion": "Acceptance cannot be completed",
                        "observed": "Welcome aboard shown"}}
    d = reports.build_defect_report(card, task(), None)
    assert d["title"] == "Acceptance completes with unsigned forms"
    assert d["severity"] == "High"                       # lifted from the description
    assert [i["caption"] for i in d["images"]] == ["proof"]   # missing file skipped
    assert d["status_label"].startswith("Draft — waiting")
    assert d["date"] == "18 December 2026"


def test_run_defects_filed_stub_when_card_is_gone():
    filed = [{"key": "QAS-9", "card_id": "Q99", "task_id": "T10", "filed_at": "2026-12-19T09:00:00",
              "env": "qa"}]
    defects = reports.run_defects(summary(), filed)
    assert len(defects) == 1 and defects[0]["filed_key"] == "QAS-9"
    assert "Only the filing record is held" in defects[0]["details"]


# ── Evidence shots ────────────────────────────────────────────────────────────

def test_collect_shots_falls_back_to_cited_order(tmp_path):
    ev = tmp_path / "W1" / "a1"
    ev.mkdir(parents=True)
    (ev / "b.png").write_bytes(b"x")
    (ev / "a.png").write_bytes(b"x")
    shots = reports.collect_shots(ev, ["b.png", "a.png", "b.png", "notes.txt"])
    assert [s["caption"] for s in shots] == ["b", "a"]   # cited order, deduped, images only


# ── The scan ──────────────────────────────────────────────────────────────────

CONTAMINATED = ("Found by the QA Agent Team (Claude Code) in run T10, item W60. "
                "Card Q4 was filed as QAS-3 by Jordan; see /home/runner/workspace/app/sync_kb.py, "
                "the orchestrator, the dispatcher, db_query and the ngrok link. QAS project staging.")

PRIVACY = {"staging_key": "QAS", "private_terms": ["Jordan"]}   # a project's own bug settings

LEGIT = ("TC8: Acceptance cannot be completed while an unsigned form remains. "
         "GET /Customers/Agreements shows seq3 type2 and seq5 type3 isAccepted=false. "
         "Pentest finding W3; package.json lists react-scripts 5.0.1; template type 3 (Visitor).")


def test_scan_catches_deliberately_contaminated_sample():
    rules = {h["rule"] for h in reports.scan_text(CONTAMINATED, **PRIVACY)}
    assert rules == {"run ID", "work-item ID", "card ID", "staging-project key", "“Claude”",
                     "“QA Agent Team”", "agent name", "tool internal", "internal path",
                     "private term", "staging-board reference"}


def test_without_project_settings_no_staging_key_or_names_are_assumed():
    rules = {h["rule"] for h in reports.scan_text(CONTAMINATED, staging_key="", private_terms=[])}
    assert "staging-project key" not in rules and "private term" not in rules


def test_scan_leaves_legitimate_qa_text_alone():
    assert reports.scan_text(LEGIT, **PRIVACY) == []


def test_sanitize_makes_contaminated_text_scan_clean():
    dirty = {"title": CONTAMINATED, "nested": [{"note": "run T10 · item W60 · card Q4 · QAS-3 · Jordan · Claude"}]}
    clean = reports.sanitize(dirty, {"T10", "W60", "Q4", "QAS-3"}, **PRIVACY)
    blob = json.dumps(clean)
    assert reports.scan_text(blob, **PRIVACY) == []
    for gone in ("T10", "W60", "Q4", "QAS-3", "Jordan", "Claude", "orchestrator", "/home/"):
        assert gone not in blob


def test_sanitize_keeps_case_ids_and_story_keys():
    clean = reports.sanitize({"t": "TC8 failed on ABC-5185; see TC17 and TC19."}, {"T10"}, **PRIVACY)
    assert clean["t"] == "TC8 failed on ABC-5185; see TC17 and TC19."


# ── Rendering ─────────────────────────────────────────────────────────────────

def test_render_defect_html_jira_shape():
    card = {"id": "Q4", "kind": "bug_draft", "title": "t", "status": "open",
            "asked_at": "2026-12-18T14:24:45", "body": DESCRIPTION,
            "payload": {"summary": "Acceptance completes with unsigned forms",
                        "description": DESCRIPTION, "files": [], "env": "qa"}}
    data = reports.build_defect_report(card, task(), None)
    clean = reports.sanitize(data, {"T10", "Q4"})
    doc = reports.render_defect_html(clean, jira=True)
    assert "Tester" in doc and ">QA<" in doc
    assert "Steps to reproduce" in doc and "Expected result" in doc and "Actual result" in doc
    assert reports.scan_text(doc) == []          # the HTML itself is already clean


def test_render_test_html_internal_keeps_run_id():
    data = reports.build_test_report(summary(), record(), None, None, [])
    doc = reports.render_test_html(data)
    assert "T10" in doc and "NOT RECORDED" in doc


# ── Endpoints ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    import oapw.web.app as web_app
    from fastapi.testclient import TestClient
    from oapw import project as projects
    from oapw.core.config import reset_config
    from oapw.team import llm
    monkeypatch.setattr(projects, "has_persona_secret", lambda slug, p: False)
    monkeypatch.setattr(web_app, "_credential_status", lambda p: {"atlassian": False, "bitbucket": False})
    reset_config()
    llm.reset()
    app = web_app.create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False,
                             manage_system=False, auth=False)
    c = TestClient(app)
    c.headers["X-OAPW-Token"] = app.state.token
    yield c


def _project(client):
    assert client.post("/api/projects", json={"slug": "acme", "name": "Acme"}).status_code == 200
    body = {"name": "Acme", "web_service": "web", "api_service": "api", "production_hosts": ["acme.com"],
            "environments": {"qa": {"mode": "full", "services": {"web": "https://qa.acme.test", "api": "https://api.acme.test"}},
                             "prod": {"mode": "full", "services": {"web": "https://acme.com"}}},
            "personas": [{"name": "qa-admin", "env": "qa", "role": "admin", "username": "a@acme.test"}],
            "knowledge": {"jira_jql": ["project = AC"], "repos": [{"url": "https://bitbucket.org/ws/r.git", "branch": "dev"}]}}
    assert client.put("/api/project", json=body).status_code == 200


def test_reports_endpoints_empty_run_and_404s(client):
    _project(client)
    r = client.post("/api/tasks", json={"title": "ABC-12", "env": "qa", "run": False})
    tid = r.json()["task"]["id"]
    listing = client.get(f"/api/tasks/{tid}/reports")
    assert listing.status_code == 200
    body = listing.json()
    assert body["test_evidence"]["cases"] == 0
    assert body["defects"] == [] and "staging board" in body["defects_note"]
    assert client.get("/api/tasks/T999/reports").status_code == 404
    assert client.get(f"/api/tasks/{tid}/reports/defect-Q99.pdf").status_code == 404
    assert client.get("/api/tasks/T999/reports/test-evidence.pdf").status_code == 404
