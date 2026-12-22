"""Reports from the run (R3): the documents the owner actually posts to Jira, generated
on demand from a run's own records — never by hand, after the fact.

Three artefacts per run, next to the run page's existing downloads:

* **Test-evidence PDF** — the proven per-story format (story, verdict, per-case
  expected/actual, step-by-step screenshots in step order), in an internal variant
  (run/item IDs kept) and a **Jira-ready** variant.
* **Defect-evidence PDF per defect recorded for the run** — from the run's bug-draft
  cards and the filed-bugs ledger, in the proven defect format, plus its Jira-ready
  variant. Defects filed outside the app are *not* in the run's records; the
  listing says so plainly instead of inventing them (audit F5).
* **Evidence pack (.zip)** — the run's own evidence files, screenshots in step order
  per item, built to a temp file. Large binaries (videos, traces) follow the bug
  reporter's own 10 MB attach rule; anything left out is named in the manifest.

The Jira-ready variants are produced by a sanitizer (IDs, agent/tool internals,
internal paths, staging references and the owner's name are scrubbed; the tester is
the neutral "QA") and are only handed out after a **banned-term scan of the produced
PDF's own text** comes back clean — if the scan finds anything, the caller must not
present the file as Jira-ready.

Honest gaps (audit F4/F14): a run with partial or externally driven data generates
from what is recorded; sections with no record say "not recorded" — results, verdicts
and evidence are never fabricated.
"""

from __future__ import annotations

import html
import json
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from oapw.team.store import evidence_root

FINAL_RESULTS = ("passed", "failed", "unverified")
TERMINAL_STAGES = ("done", "failed", "blocked")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
TEXT_SUFFIXES = {".json", ".txt", ".md", ".log", ".xml", ".csv", ".tsv", ".html"}
BIG_FILE_CAP = 10_000_000          # the bug reporter's video-attach rule, reused for the pack

# The furniture of the proven per-story PDFs (goal files, 2026-12-22 builds).
CSS = """
body { font-family: DejaVu Sans, Arial, sans-serif; font-size: 10.5pt; line-height: 1.45; color: #111; margin: 0; }
h1 { font-size: 19pt; line-height: 1.25; margin: 0 0 12px; page-break-after: avoid; }
h2 { font-size: 13.5pt; margin: 22px 0 8px; page-break-after: avoid; }
h3 { font-size: 11.5pt; margin: 18px 0 6px; page-break-after: avoid; }
table { border-collapse: collapse; width: 100%; margin: 8px 0 14px; font-size: 9.5pt; }
th, td { border: 1px solid #bbbbbb; padding: 4px 6px; vertical-align: top; text-align: left; }
th { background: #eeeeee; }
table.meta td.k, table.ea td.k { background: #eeeeee; font-weight: bold; width: 21%; }
code { font-family: DejaVu Sans Mono, monospace; font-size: 8.6pt; background: #f2f2f2; padding: 0 2px; overflow-wrap: anywhere; word-break: break-word; }
pre { background: #f7f7f7; border: 1px solid #ddd; padding: 6px; font-size: 8.6pt; white-space: pre-wrap; overflow-wrap: anywhere; }
pre code { background: transparent; padding: 0; }
.vfail { color: #b00020; font-weight: bold; }
.vpass { color: #0a7a2f; font-weight: bold; }
.vunv { color: #9a6a00; font-weight: bold; }
img.shot { max-width: 100%; border: 1px solid #cccccc; margin: 4px 0 2px; }
.shotbox { page-break-inside: avoid; }
.cap { font-size: 8.5pt; color: #444444; margin: 0 0 10px; }
.note { background: #f7f7f7; border: 1px solid #dddddd; padding: 6px 8px; }
@page { size: A4; margin: 20mm 21mm 18mm; }
"""
MARGIN = {"top": "20mm", "bottom": "18mm", "left": "21mm", "right": "21mm"}

_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def fmt_date(iso: str) -> str:
    """'2026-12-22T…' → '22 December 2026' (the proven format's date style)."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", iso or "")
    if not m:
        return (iso or "")[:10]
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{day} {_MONTHS[month - 1]} {year}" if 1 <= month <= 12 else iso[:10]


def _ymd(iso: str) -> str:
    return (iso or "")[:10].replace("-", "")


# ── Gathering a run's records ─────────────────────────────────────────────────

def load_design_full(source_ref: str, folder: Path | None = None) -> dict[str, Any] | None:
    """The latest saved design JSON for a story (full body, incl. its cases) — the
    same matching rule flow.load_design uses, for runs whose design was saved in the
    app but whose cases never joined the run's test record (externally driven runs)."""
    if not source_ref:
        return None
    if folder is None:
        from oapw.project import current
        project = current()
        if project is None:
            return None
        folder = Path(project.folder) / "designs"
    if not folder.is_dir():
        return None
    best: dict[str, Any] | None = None
    for path in folder.glob("*.json"):
        if path.name.endswith(".sources.json"):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("story") == source_ref:
            if best is None or str(data.get("saved", "")) > str(best.get("saved", "")):
                best = data
    return best


def gather(task_id: str) -> dict[str, Any]:
    """Everything the reports are built from, gathered once (the run page's own
    summary + test record, the R1 flow, the full design file, the filed-bugs rows)."""
    from oapw.team import flow
    from oapw.team.report import task_summary, test_record
    summary = task_summary(task_id)
    record = test_record(task_id, summary)
    try:
        flow_data = flow.run_flow(task_id, summary, record)
    except Exception:
        flow_data = None
    task = summary["task"]
    design = load_design_full(task.get("source_ref") or "")
    return {"summary": summary, "record": record, "flow": flow_data,
            "design": design, "filed": flow.filed_for(task_id)}


# ── Evidence helpers ──────────────────────────────────────────────────────────

def _shot_caption(path: Path) -> str:
    name = re.sub(r"^\d+_", "", path.stem).replace("_", " ").strip()
    return name or path.stem


def collect_shots(evidence_dir: str | Path, cited: list[str] | None = None) -> list[dict[str, Any]]:
    """A run item's screenshots in step order: the shots folder's numbered files
    (the drivers number every page/action shot sequentially — that numbering *is*
    the step order), or, when the folder holds none, the images the checks cited,
    in cited order."""
    base = Path(evidence_dir) if evidence_dir else None
    if base is None or not base.is_dir():
        return []
    shots_dir = base / "shots"
    found: list[Path] = []
    if shots_dir.is_dir():
        found = sorted((p for p in shots_dir.iterdir()
                        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES),
                       key=lambda p: p.name)
    if not found and cited:
        seen: set[str] = set()
        for ref in cited:
            if ref in seen or Path(ref).suffix.lower() not in IMAGE_SUFFIXES:
                continue
            seen.add(ref)
            path = base / ref
            if path.is_file():
                found.append(path)
    return [{"path": str(p), "caption": _shot_caption(p)} for p in found]


def _expected_actual(evidence_dir: str | Path) -> dict[str, tuple[str, str]]:
    """criterion → (expected, actual) from the item's raw evidence.json — the
    deterministic checks record the compared values there; the run summary
    keeps only verdict + explanation."""
    path = Path(evidence_dir) / "evidence.json" if evidence_dir else None
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {c.get("criterion", ""): (str(c.get("expected", "")), str(c.get("actual", "")))
            for c in data.get("criteria", [])}


# ── Test-evidence report data ─────────────────────────────────────────────────

def derive_verdict(cases: list[dict], others: list[dict]) -> dict[str, Any]:
    """The headline verdict, from case results first, then other recorded checks.
    Nothing finished → 'Not recorded' (never a guessed label)."""
    res = [c.get("result", "") for c in cases]
    fin = [r for r in res if r in FINAL_RESULTS]
    other_fin = [o.get("verdict", "") for o in others if o.get("verdict") in FINAL_RESULTS]
    passed = fin.count("passed") + other_fin.count("passed")
    failed = fin.count("failed") + other_fin.count("failed")
    unverified = fin.count("unverified") + other_fin.count("unverified")
    not_run = sum(1 for r in res if r in ("not run", "running"))
    if not fin and not other_fin:
        label = "Not recorded"
    elif failed:
        label = "FAIL"
    elif passed and (unverified or not_run):
        label = "PARTIAL"
    elif passed:
        label = "PASS"
    else:
        label = "UNVERIFIED"
    return {"label": label, "passed": passed, "failed": failed, "unverified": unverified,
            "cases": len(cases), "cases_finished": len(fin), "cases_not_run": not_run,
            "other_checks": len(others)}


def _case_view(case: dict, items_by_id: dict[str, dict]) -> dict[str, Any]:
    runs = case.get("runs") or []
    chosen = next((r for r in reversed(runs) if r.get("stage") in TERMINAL_STAGES),
                  runs[-1] if runs else None)
    checks: list[dict[str, Any]] = []
    shots: list[dict[str, Any]] = []
    if chosen is not None:
        item = items_by_id.get(chosen.get("item", ""), {})
        ea = _expected_actual(item.get("evidence_dir_abs", ""))
        cited: list[str] = []
        for ch in chosen.get("checks") or []:
            exp, act = ea.get(ch.get("criterion", ""), ("", ""))
            checks.append({"criterion": ch.get("criterion", ""), "verdict": ch.get("verdict", ""),
                           "explanation": ch.get("explanation", ""), "method": ch.get("method", ""),
                           "expected": exp, "actual": act})
            cited += [e.get("ref", "") for e in ch.get("evidence") or []]
        shots = collect_shots(item.get("evidence_dir_abs", ""), cited)
    return {"id": case.get("id", ""), "title": case.get("title", ""), "type": case.get("type", ""),
            "role": case.get("role", ""), "preconditions": case.get("preconditions", ""),
            "steps": list(case.get("steps") or []), "expected": list(case.get("expected") or []),
            "result": case.get("result", ""), "why": case.get("why", ""),
            "runs_n": len(runs), "checks": checks, "shots": shots, "designed_only": False}


def _other_view(other: dict, items_by_id: dict[str, dict]) -> dict[str, Any]:
    item = items_by_id.get(other.get("item", ""), {})
    ea = _expected_actual(item.get("evidence_dir_abs", ""))
    cited: list[str] = []
    checks = []
    for ch in other.get("checks") or []:
        exp, act = ea.get(ch.get("criterion", ""), ("", ""))
        checks.append({"criterion": ch.get("criterion", ""), "verdict": ch.get("verdict", ""),
                       "explanation": ch.get("explanation", ""), "method": "",
                       "expected": exp, "actual": act})
        cited += [e.get("ref", "") for e in ch.get("evidence") or []]
    return {"item": other.get("item", ""), "title": item.get("title") or other.get("title", ""),
            "agent": other.get("agent", ""), "stage": other.get("stage", ""),
            "verdict": other.get("verdict", ""), "summary": other.get("summary", ""),
            "checks": checks, "shots": collect_shots(item.get("evidence_dir_abs", ""), cited)}


def build_test_report(summary: dict, record: dict, flow_data: dict | None,
                      design: dict | None, filed: list[dict]) -> dict[str, Any]:
    """Pure assembly: the run's records in, the report's data out (unit-tested
    without a database). Filesystem access is limited to reading the evidence
    folders the records point at."""
    task = summary["task"]
    items_by_id = {i["id"]: i for i in summary.get("items") or []}
    cases = [_case_view(c, items_by_id) for c in record.get("cases") or []]
    designed_only = False
    if not cases and design and design.get("cases"):
        designed_only = True
        for c in design["cases"]:
            cases.append({"id": c.get("id", ""), "title": c.get("title", ""), "type": c.get("type", ""),
                          "role": c.get("role", ""), "preconditions": c.get("preconditions", ""),
                          "steps": list(c.get("steps") or []), "expected": list(c.get("criteria") or []),
                          "result": "not recorded", "why": "", "runs_n": 0, "checks": [], "shots": [],
                          "designed_only": True})
    others = [_other_view(o, items_by_id) for o in record.get("other_checks") or []]
    verdict = derive_verdict(cases, others)
    stages = {s["key"]: s for s in (flow_data or {}).get("stages") or []}
    gaps: list[str] = []
    if designed_only:
        gaps.append("The test cases below were designed and saved in the app, but no execution "
                    "of them is recorded in the app — the results shown are only the checks the "
                    "app does hold (see “Other recorded checks”).")
    if not cases and not others:
        gaps.append("No test cases or checks are recorded in the app for this run.")
    if record.get("design_note"):
        gaps.append(f"Test design: {record['design_note']}")
    if verdict["cases_not_run"]:
        gaps.append(f"{verdict['cases_not_run']} designed case(s) have no recorded result.")
    vstage = stages.get("verdict") or {}
    if vstage.get("state") != "done":
        gaps.append("No final verdict is recorded in the app for this run.")
    if stages.get("readiness", {}).get("state") == "not_recorded":
        gaps.append("No readiness check is recorded in the app for this run.")
    return {
        "task_id": task.get("id", ""), "story": task.get("source_ref") or task.get("title", ""),
        "title": task.get("title", ""), "story_title": (design or {}).get("title", ""),
        "env": task.get("env", ""), "created_at": task.get("created_at", ""),
        "date": fmt_date(task.get("created_at", "")),
        "verdict": verdict,
        "flow_verdict": vstage.get("summary", ""),
        "readiness": (stages.get("readiness") or {}).get("summary", ""),
        "defects_summary": (stages.get("defects") or {}).get("summary", ""),
        "cases": cases, "others": others, "gaps": gaps,
        "defects": run_defects(summary, filed),
        "screenshots": sum(len(c["shots"]) for c in cases) + sum(len(o["shots"]) for o in others),
    }


# ── Defect-evidence report data ───────────────────────────────────────────────

def parse_defect_description(text: str) -> dict[str, Any]:
    """Split a bug draft's description into the proven defect format's sections.

    The bug reporter writes: header lines (Environment / Signed in as /
    Preconditions), 'Steps to reproduce:' with numbered steps, then one
    'Expected:' / 'Actual:' pair per failed check, then trailing notes. Anything
    that does not match that shape falls back to the full text under 'details' —
    nothing is dropped and nothing is invented."""
    out: dict[str, Any] = {"context": [], "preconditions": "", "steps": [],
                           "expected": "", "actual": "", "details": "", "severity": ""}
    body = (text or "").strip()
    if not body:
        return out
    m = re.search(r"(?im)^steps to reproduce:?\s*$", body)
    if not m:
        out["details"] = body
        return out
    header, rest = body[:m.start()].strip(), body[m.end():]
    for line in header.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("preconditions:"):
            out["preconditions"] = line.split(":", 1)[1].strip()
        elif line.lower().startswith("environment:"):
            continue                      # the report's meta table carries the environment
        else:
            out["context"].append(line)
    step_lines: list[str] = []
    for line in rest.splitlines():
        if re.match(r"(?i)^(expected|actual):", line.strip()):
            break
        step_lines.append(line)
    steps_text = "\n".join(step_lines)
    steps = [re.sub(r"^\s*\d+[.)]\s*", "", ln).strip() for ln in steps_text.splitlines()]
    out["steps"] = [s for s in steps if s]
    expected = [x.strip() for x in re.findall(r"(?ims)^expected:\s*(.*?)(?=^actual:|^expected:|\Z)", rest)]
    actual = [x.strip() for x in re.findall(r"(?ims)^actual:\s*(.*?)(?=^expected:|^actual:|\Z)", rest)]
    out["expected"] = "\n\n".join(x for x in expected if x)
    out["actual"] = "\n\n".join(x for x in actual if x)
    # The last Actual block runs to the end of the text, so it also swallows the
    # draft's trailing lines: a suggested severity (lifted into the meta table)
    # and the notes that belong under Details (similar bugs, server errors, the
    # attribution line). Lift them out so Actual stays the observed behaviour.
    sev = re.search(r"(?im)^severity(?:\s*\(suggested\))?\s*:\s*(.+)$", out["actual"])
    if sev:
        out["severity"] = sev.group(1).strip()
        out["actual"] = (out["actual"][:sev.start()] + out["actual"][sev.end():]).strip()
    cut = len(out["actual"])
    for marker in ("Found by", "Similar open bugs:", "Server errors logged"):
        idx = out["actual"].find("\n" + marker)
        if idx >= 0:
            cut = min(cut, idx)
    if cut < len(out["actual"]):
        out["details"] = out["actual"][cut:].strip()
        out["actual"] = out["actual"][:cut].strip()
    return out


def build_defect_report(card: dict, task: dict, filed_row: dict | None, n: int = 1) -> dict[str, Any]:
    """One defect's report data from its bug-draft card (+ its filed-bugs row when
    the app itself filed it). Severity is reported only when the record holds it."""
    payload = card.get("payload") or {}
    parsed = parse_defect_description(payload.get("description") or card.get("body") or "")
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in payload.get("files") or []:
        path = Path(str(raw))
        if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file() and str(path) not in seen:
            seen.add(str(path))
            images.append({"path": str(path), "caption": _shot_caption(path)})
    if filed_row:
        status = f"Filed as {filed_row.get('key', '')} on {fmt_date(filed_row.get('filed_at', ''))}"
    elif card.get("status") == "open":
        status = "Draft — waiting for your decision (not filed)"
    else:
        status = "Draft — decided (not filed from the app)"
    out = {
        "card_id": card.get("id", ""), "n": n,
        "title": payload.get("summary") or card.get("title", ""),
        "story": task.get("source_ref") or task.get("title", ""),
        "story_title": task.get("title", ""),
        "env": payload.get("env") or task.get("env", ""),
        "date": fmt_date(card.get("asked_at", "") or task.get("created_at", "")),
        "asked_at": card.get("asked_at", ""),
        "status_label": status, "filed_key": (filed_row or {}).get("key", ""),
        "criterion": payload.get("criterion", ""), "observed": payload.get("observed", ""),
        "images": images, **parsed,
    }
    out["severity"] = (payload.get("severity") or payload.get("priority")
                       or out.get("severity", ""))
    return out


def run_defects(summary: dict, filed: list[dict]) -> list[dict[str, Any]]:
    """The defects recorded in the app for this run: its bug-draft cards, joined
    with the filed-bugs ledger. A ledger row whose card is gone still yields a
    stub (the filing is a fact; its detail is not held any more)."""
    task = summary["task"]
    by_card = {f.get("card_id", ""): f for f in filed}
    defects: list[dict[str, Any]] = []
    seen_cards: set[str] = set()
    drafts = sorted((c for c in summary.get("cards") or [] if c.get("kind") == "bug_draft"),
                    key=lambda c: c.get("id", ""))
    for i, card in enumerate(drafts, 1):
        seen_cards.add(card.get("id", ""))
        defects.append(build_defect_report(card, task, by_card.get(card.get("id", "")), i))
    extra = [f for f in filed if f.get("card_id", "") not in seen_cards]
    for j, row in enumerate(extra, len(defects) + 1):
        defects.append({
            "card_id": row.get("card_id", ""), "n": j, "title": f"Filed defect {row.get('key', '')}",
            "story": task.get("source_ref") or task.get("title", ""), "story_title": task.get("title", ""),
            "severity": "", "env": row.get("env", "") or task.get("env", ""),
            "date": fmt_date(row.get("filed_at", "")), "asked_at": row.get("filed_at", ""),
            "status_label": f"Filed as {row.get('key', '')} on {fmt_date(row.get('filed_at', ''))}",
            "filed_key": row.get("key", ""), "criterion": "", "observed": "", "images": [],
            "context": [], "preconditions": "", "steps": [], "expected": "", "actual": "",
            "details": "Only the filing record is held in the app for this defect; the draft "
                       "it was filed from is no longer held.",
        })
    return defects


# ── The Jira-ready sanitizer and the banned-term scan ─────────────────────────
#
# Rules for anything posted to a real Jira story: no run/item/card IDs, no agent
# or role names, no "Claude" / QA Agent Team / tool internals, no internal paths;
# the tester is the neutral "QA". Each project may add its own in its bug
# settings: a private staging board's key (``bugs.staging_key``: its issue keys
# and "<KEY> board" mentions are scrubbed) and private terms such as the
# tester's own name (``bugs.private_terms``). The sanitizer scrubs the report
# data; the scan then checks the *produced PDF's own text* — a Jira-ready file is
# only handed out when the scan returns zero hits.

_AGENT_NAMES = ("orchestrator", "dispatcher", "bug_reporter", "test_designer",
                "story_reviewer", "tms_sync", "cross_browser", "subagent")

SCAN_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("run ID", re.compile(r"\bT\d{1,3}\b")),
    ("work-item ID", re.compile(r"\bW\d{2,4}\b")),          # 2+ digits: the pentest finding "W3" is not an item ID
    ("card ID", re.compile(r"\bQ\d{1,3}\b")),
    ("“Claude”", re.compile(r"(?i)\bclaude\b")),
    ("“QA Agent Team”", re.compile(r"(?i)qa agent team")),
    ("agent name", re.compile(r"(?i)" + "|".join(_AGENT_NAMES))),
    ("tool internal", re.compile(r"(?i)\bmcp\b|db_query|ngrok|\boapw\b")),
    ("internal path", re.compile(r"/home/|oapw-home|[\w.-]+\.py\b")),
]

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")


def _project_privacy() -> tuple[str, list[str]]:
    """(staging key, private terms) from the active project's bug settings."""
    try:
        from oapw import project as projects
        p = projects.current()
    except Exception:
        return "", []
    if not p:
        return "", []
    key = (p.bugs.staging_key or "").strip().upper()
    terms = [t.strip() for t in (p.bugs.private_terms or []) if t and t.strip()]
    return (key if _KEY_RE.match(key) else ""), terms


def _privacy(staging_key: str | None, private_terms: list[str] | None) -> tuple[str, list[str]]:
    if staging_key is None and private_terms is None:
        return _project_privacy()
    key = (staging_key or "").strip().upper()
    return (key if _KEY_RE.match(key) else ""), [t.strip() for t in (private_terms or []) if t and t.strip()]


def scan_rules(staging_key: str | None = None,
               private_terms: list[str] | None = None) -> list[tuple[str, re.Pattern[str]]]:
    """The built-in rules plus the project's own (staging key, private terms).
    With neither argument given, the active project's bug settings are used."""
    key, terms = _privacy(staging_key, private_terms)
    rules = list(SCAN_RULES)
    if key:
        rules.append(("staging-project key", re.compile(rf"\b{key}-\d+\b")))
        rules.append(("staging-board reference", re.compile(rf"(?i)\b{key} (project|staging|board)\b")))
    for term in terms:
        rules.append(("private term", re.compile(rf"(?i)(?<!\w){re.escape(term)}(?!\w)")))
    return rules


def scan_text(text: str, staging_key: str | None = None,
              private_terms: list[str] | None = None) -> list[dict[str, str]]:
    """Banned-term hits in a document's text: one entry per rule that matched,
    with the first offending sample. An empty list means the text is clean."""
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, rx in scan_rules(staging_key, private_terms):
        if name in seen:
            continue
        m = rx.search(text or "")
        if m:
            hits.append({"rule": name, "sample": m.group(0)})
            seen.add(name)
    return hits


def pdf_text(pdf_bytes: bytes) -> str:
    """The text layer of a produced PDF — what the scan judges (and what a reader
    copying from the PDF would see)."""
    import io

    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _scrub(text: Any, ids: set[str], staging_key: str = "", private_terms: tuple[str, ...] = ()) -> str:
    t = str(text or "")
    if not t:
        return ""
    t = re.sub(r"(?im)^Found by.*$", "", t)                       # bug-reporter attribution line
    for i in sorted(ids, key=len, reverse=True):
        if i:
            t = re.sub(rf"\b{re.escape(i)}\b", "", t)
    t = re.sub(r"(?i)qa agent team", "QA", t)
    t = re.sub(r"(?i)\bclaude\b", "QA", t)
    if staging_key:
        t = re.sub(rf"\b{staging_key}-\d+\b", "the related defect", t)
        t = re.sub(rf"(?i)\b{staging_key} (project|staging|board)\b", "the staging board", t)
    for name in _AGENT_NAMES:
        t = re.sub(rf"(?i)\b{name}\b", "QA", t)
    for term in sorted(private_terms, key=len, reverse=True):
        t = re.sub(rf"(?i)(?<!\w){re.escape(term)}(?!\w)", "QA", t)
    t = re.sub(r"https?://\S*ngrok\S*", "", t)
    t = re.sub(r"(?i)\bmcp\b|db_query|\boapw\b", "", t)
    t = re.sub(r"[\w./~-]*oapw-home[\w./~-]*", "", t)
    t = re.sub(r"/home/[\w./~-]*", "", t)
    t = re.sub(r"[\w.-]+\.py\b", "", t)
    t = re.sub(r"\bT\d{1,3}\b", "", t)                            # leftover run IDs (TC… case IDs are untouched:
    t = re.sub(r"\bW\d{2,4}\b", "", t)                            # the digit must follow the letter directly)
    t = re.sub(r"\bQ\d{1,3}\b", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\s+([.,;:])", r"\1", t)
    t = re.sub(r"\(\s*\)", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def sanitize(obj: Any, ids: set[str] | None = None, staging_key: str | None = None,
             private_terms: list[str] | None = None) -> Any:
    """Deep-scrub every string in a report-data structure for the Jira-ready
    variant. Structure (counts, verdicts, image paths) is untouched — image
    *paths* never reach the document; only the images themselves do. Without
    ``staging_key`` / ``private_terms`` the active project's bug settings apply."""
    key, terms = _privacy(staging_key, private_terms)
    return _sanitize(obj, ids or set(), key, tuple(terms))


def _sanitize(obj: Any, ids: set[str], key: str, terms: tuple[str, ...]) -> Any:
    if isinstance(obj, str):
        return _scrub(obj, ids, key, terms)
    if isinstance(obj, list):
        return [_sanitize(x, ids, key, terms) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in ("path",) else _sanitize(v, ids, key, terms)) for k, v in obj.items()}
    return obj


def known_ids(data: dict) -> set[str]:
    """The identifiers of this run that must never reach a Jira-ready document:
    the run ID, its defect card IDs, and the work-item IDs in its records."""
    ids = {data.get("task_id", "")}
    for d in data.get("defects") or []:
        ids.add(d.get("card_id", ""))
        ids.add(d.get("filed_key", ""))
    for o in data.get("others") or []:
        ids.add(o.get("item", ""))
    ids.discard("")
    return ids


# ── HTML rendering (the proven per-story furniture) ───────────────────────────

_VCLASS = {"passed": "vpass", "failed": "vfail", "unverified": "vunv",
           "PASS": "vpass", "FAIL": "vfail", "PARTIAL": "vunv", "UNVERIFIED": "vunv"}


def _v(word: str) -> str:
    w = (word or "").upper()
    return f'<span class="{_VCLASS.get(w.lower(), _VCLASS.get(w, ""))}">{html.escape(w or "—")}</span>'


def _wrap(body: str) -> str:
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
            + CSS + "</style></head><body>" + body + "</body></html>")


def _meta(rows: list[tuple[str, str]]) -> str:
    return ('<table class="meta">' + "".join(
        f'<tr><td class="k">{html.escape(k)}</td><td>{v}</td></tr>' for k, v in rows) + "</table>")


def _shots_html(shots: list[dict]) -> str:
    out = []
    for s in shots:
        uri = Path(s["path"]).as_uri()
        out.append(f'<div class="shotbox"><img class="shot" src="{uri}"/>'
                   f'<p class="cap">{html.escape(s["caption"])}</p></div>')
    return "".join(out)


def _counts_line(v: dict) -> str:
    parts = [f"{v['passed']} passed", f"{v['failed']} failed", f"{v['unverified']} unverified"]
    if v["cases_not_run"]:
        parts.append(f"{v['cases_not_run']} not run")
    return " · ".join(parts)


def _checks_table(checks: list[dict], jira: bool) -> str:
    if not checks:
        return ""
    rows = []
    for ch in checks:
        actual = ch["explanation"]
        if ch.get("expected") or ch.get("actual"):
            actual = (f"Expected value: {ch['expected']}\nActual value: {ch['actual']}"
                      + (f"\n{actual}" if actual else ""))
        rows.append(
            f'<tr><td class="k">{html.escape(ch["criterion"])}</td>'
            f'<td>{_v(ch["verdict"])}</td>'
            f'<td>{html.escape(actual).replace(chr(10), "<br/>")}</td></tr>')
    return ('<table class="ea"><tr><th>Check</th><th>Result</th><th>What was seen</th></tr>'
            + "".join(rows) + "</table>")


def render_test_html(data: dict, jira: bool = False) -> str:
    """The per-story test-evidence document. The internal variant keeps the run's
    IDs and the flow's own words; the Jira-ready variant is the same document from
    sanitized data, with the neutral 'QA' tester attribution."""
    e = html.escape
    story = data["story"]
    title_line = data["story_title"] or (data["title"] if data["title"] != story else "")
    v = data["verdict"]
    rows = [("Story", e(story) + (f" — {e(title_line)}" if title_line else "")),
            ("Environment", e(data["env"].upper() if data["env"] else "—")),
            ("Test date", e(data["date"]))]
    if jira:
        rows.append(("Tester", "QA"))
    else:
        rows.append(("Run", e(data["task_id"])))
        if data["readiness"]:
            rows.append(("Readiness", e(data["readiness"])))
    rows.append(("Verdict", _v(v["label"])))
    rows.append(("Results", e(f"{v['cases']} case(s) · {_counts_line(v)}"
                              + (f" · {v['other_checks']} other recorded check(s)" if v["other_checks"] else ""))))
    body = [f"<h1>{e(story)} — Test Evidence</h1>"]
    if title_line:
        body.append(f"<p>{e(story)}: {e(title_line)}</p>")
    body.append(_meta(rows))
    if jira:
        body.append(f"<h2>Findings</h2><p>Verdict: {_v(v['label'])} — {_e_counts_sentence(v)}</p>")
    elif data["flow_verdict"]:
        body.append(f"<h2>Verdict summary</h2><p>{e(data['flow_verdict'])}</p>")
    if data["cases"]:
        body.append("<h2>Results summary</h2><table><tr><th>Case</th><th>Result</th></tr>"
                    + "".join(f'<tr><td>{e(c["id"])} — {e(c["title"])}</td><td>{_v(c["result"])}</td></tr>'
                              for c in data["cases"]) + "</table>")
    for c in data["cases"]:
        body.append(f'<h3>{e(c["id"])}: {e(c["title"])} — {_v(c["result"])}</h3>')
        if c["designed_only"]:
            body.append('<p class="note">Designed and saved; no execution of this case is '
                        "recorded. The case is listed so the design is visible; no result is claimed.</p>")
        if c["preconditions"]:
            body.append(f"<p><strong>Preconditions:</strong> {e(c['preconditions'])}</p>")
        if c["steps"]:
            body.append("<p><strong>Steps:</strong></p><ol>"
                        + "".join(f"<li>{e(s)}</li>" for s in c["steps"]) + "</ol>")
        if c["expected"]:
            body.append("<p><strong>Expected:</strong></p><ul>"
                        + "".join(f"<li>{e(x)}</li>" for x in c["expected"]) + "</ul>")
        if c["why"] and c["result"] not in ("passed", ""):
            body.append(f"<p><strong>Why not passed:</strong> {e(c['why'])}</p>")
        body.append(_checks_table(c["checks"], jira))
        if c["shots"]:
            body.append(f"<p><strong>Evidence — step by step ({len(c['shots'])} screenshot(s)):</strong></p>"
                        + _shots_html(c["shots"]))
        elif not c["designed_only"]:
            body.append('<p class="note">No screenshots are recorded for this case.</p>')
    if data["others"]:
        body.append("<h2>Other recorded checks</h2>")
        for o in data["others"]:
            label = o["verdict"] or o["stage"]
            head = f'{e(o["title"])} — {_v(label)}' if jira else \
                f'{e(o["item"])} · {e(o["title"])} — {_v(label)}'
            body.append(f"<h3>{head}</h3>")
            if o["summary"]:
                body.append(f"<p>{e(o['summary'])}</p>")
            body.append(_checks_table(o["checks"], jira))
            if o["shots"]:
                body.append(f"<p><strong>Evidence — step by step ({len(o['shots'])} screenshot(s)):</strong></p>"
                            + _shots_html(o["shots"]))
    if jira:
        if data["defects"]:
            body.append("<p>Defect evidence for this run is provided in a separate document.</p>")
    elif data["defects_summary"]:
        body.append(f"<h2>Defect drafts</h2><p>{e(data['defects_summary'])}</p>")
    if data["gaps"]:
        body.append("<h2>What is not recorded</h2><ul>"
                    + "".join(f"<li>{e(g)}</li>" for g in data["gaps"]) + "</ul>")
    return _wrap("".join(body))


def _e_counts_sentence(v: dict) -> str:
    bits = []
    if v["cases"]:
        bits.append(f"{v['cases']} case(s) checked: {v['passed']} passed, "
                    f"{v['failed']} failed, {v['unverified']} unverified")
        if v["cases_not_run"]:
            bits.append(f"{v['cases_not_run']} case(s) have no recorded result")
    if v["other_checks"]:
        bits.append(f"{v['other_checks']} other check(s) recorded")
    return "; ".join(bits) + ("." if bits else "No results are recorded for this run.")


def render_defect_html(data: dict, jira: bool = False) -> str:
    """The per-defect evidence document, in the proven defect format."""
    e = html.escape
    story = data["story"]
    multi = data.get("_multi", False)
    h1 = f"{e(story)} — Defect {data['n']} Evidence" if multi else f"{e(story)} — Defect Evidence"
    rows = [("Source story", e(story) + (f" — {e(data['story_title'])}" if data["story_title"] != story else "")),
            ("Severity", e(data["severity"] or "Not recorded")),
            ("Environment", e(data["env"].upper() if data["env"] else "—")),
            ("Test date", e(data["date"]))]
    if jira:
        rows.append(("Tester", "QA"))
    else:
        rows.append(("Recorded as", e(f"{data['card_id']} · {data['status_label']}")))
    body = [f"<h1>{h1}</h1>", "<h2>Defect</h2>",
            f"<p><strong>Title:</strong> {e(data['title'])}</p>", _meta(rows)]
    for line in data["context"]:
        body.append(f"<p>{e(line)}</p>")
    if data["preconditions"]:
        body.append(f"<p><strong>Preconditions:</strong> {e(data['preconditions'])}</p>")
    if data["steps"]:
        body.append("<h2>Steps to reproduce</h2><ol>"
                    + "".join(f"<li>{e(s)}</li>" for s in data["steps"]) + "</ol>")
    if data["expected"]:
        body.append(f"<h2>Expected result</h2><p>{e(data['expected']).replace(chr(10), '<br/>')}</p>")
    if data["actual"]:
        body.append(f"<h2>Actual result</h2><p>{e(data['actual']).replace(chr(10), '<br/>')}</p>")
    if data["criterion"] and not data["expected"]:
        body.append(f"<h2>Expected result</h2><p>{e(data['criterion'])}</p>")
    if data["observed"] and not data["actual"]:
        body.append(f"<h2>Actual result</h2><p>{e(data['observed'])}</p>")
    body.append("<h2>Evidence</h2>")
    if data["images"]:
        body.append(_shots_html(data["images"]))
    else:
        body.append('<p class="note">No screenshots are attached to this defect record.</p>')
    if data["details"]:
        body.append(f"<h2>Details</h2><p>{e(data['details']).replace(chr(10), '<br/>')}</p>")
    return _wrap("".join(body))


# ── PDF rendering (markdown → HTML → headless Chromium, as the proven builds) ──

async def html_to_pdf(html_text: str) -> bytes:
    from playwright.async_api import async_playwright
    with tempfile.TemporaryDirectory(prefix="oapw-report-") as td:
        path = Path(td) / "report.html"
        path.write_text(html_text, encoding="utf-8")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                await page.goto(path.as_uri())
                await page.wait_for_timeout(500)
                return await page.pdf(format="A4", print_background=True, margin=MARGIN)
            finally:
                await browser.close()


def _safe_story(story: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", story or "run").strip("-") or "run"


def test_pdf_name(data: dict) -> str:
    return f"{_safe_story(data['story'])}-Test-Evidence-{_ymd(data['created_at'])}.pdf"


def defect_pdf_name(data: dict, multi: bool) -> str:
    base = _safe_story(data["story"])
    return (f"{base}-Defect-{data['n']}-Evidence-{_ymd(data['asked_at'])}.pdf" if multi
            else f"{base}-Defect-Evidence-{_ymd(data['asked_at'])}.pdf")


async def test_pdf(task_id: str, jira: bool = False) -> tuple[bytes, str, list[dict[str, str]]]:
    """(pdf bytes, filename, scan hits). For the Jira-ready variant the hits are
    the banned-term scan of the produced PDF: non-empty means *do not serve*."""
    got = gather(task_id)
    data = build_test_report(got["summary"], got["record"], got["flow"], got["design"], got["filed"])
    if jira:
        data = sanitize(data, known_ids(data))
    pdf = await html_to_pdf(render_test_html(data, jira=jira))
    return pdf, test_pdf_name(data), scan_text(pdf_text(pdf)) if jira else []


async def defect_pdf(task_id: str, card_id: str, jira: bool = False) -> tuple[bytes, str, list[dict[str, str]]]:
    got = gather(task_id)
    data = build_test_report(got["summary"], got["record"], got["flow"], got["design"], got["filed"])
    match = next((d for d in data["defects"] if d["card_id"] == card_id), None)
    if match is None:
        raise KeyError(card_id)
    multi = len(data["defects"]) > 1
    one = dict(match, _multi=multi)
    if jira:
        one = sanitize(one, known_ids(data))
        one["_multi"] = multi
    pdf = await html_to_pdf(render_defect_html(one, jira=jira))
    return pdf, defect_pdf_name(match, multi), scan_text(pdf_text(pdf)) if jira else []


# ── Evidence pack ─────────────────────────────────────────────────────────────

def _item_sort_key(item_id: str) -> tuple[int, str]:
    m = re.search(r"(\d+)$", item_id or "")
    return (int(m.group(1)) if m else 0, item_id or "")


def pack_plan(summary: dict) -> tuple[list[tuple[str, Path]], list[tuple[str, int, str]]]:
    """(entries, excluded) for the run's evidence pack: (arcname, source path)
    pairs in step order — per item (numeric order), screenshots first within each
    attempt folder — plus the files left out by the big-file rule, with sizes."""
    root = evidence_root().resolve()
    entries: list[tuple[str, Path]] = []
    excluded: list[tuple[str, int, str]] = []
    items = sorted((i for i in summary.get("items") or [] if i.get("evidence_dir_abs")),
                   key=lambda i: _item_sort_key(i["id"]))
    for item in items:
        base = Path(item["evidence_dir_abs"])
        if not base.is_dir():
            continue
        try:
            rel_base = base.resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        files = sorted((p for p in base.rglob("*") if p.is_file()),
                       key=lambda p: (0 if p.parent.name == "shots" else 1,
                                      p.relative_to(base).as_posix()))
        for path in files:
            arc = f"{rel_base}/{path.relative_to(base).as_posix()}"
            suffix = path.suffix.lower()
            if suffix in IMAGE_SUFFIXES or suffix in TEXT_SUFFIXES or path.stat().st_size <= BIG_FILE_CAP:
                entries.append((arc, path))
            else:
                excluded.append((arc, path.stat().st_size,
                                 f"larger than {BIG_FILE_CAP // 1_000_000} MB — kept in the app only"))
    return entries, excluded


def build_evidence_pack(task_id: str, out_path: Path) -> dict[str, Any]:
    """Write the run's evidence pack to out_path (a temp file — the caller serves
    and unlinks it). Files are streamed from disk one by one; the store is never
    loaded wholesale."""
    from oapw.team.report import save_test_record, task_summary
    summary = task_summary(task_id)
    task = summary["task"]
    entries, excluded = pack_plan(summary)
    record_dir = save_test_record(task_id)
    lines = [f"Evidence pack — {task.get('source_ref') or task.get('title', '')} "
             f"(run {task_id}, environment {task.get('env', '')})",
             "Screenshots are in step order inside each item's shots folder "
             "(the file names carry the step numbers).", ""]
    per_item: dict[str, int] = {}
    for arc, _ in entries:
        per_item[arc.split("/")[0]] = per_item.get(arc.split("/")[0], 0) + 1
    lines += [f"{item}: {n} file(s)" for item, n in sorted(per_item.items(), key=lambda kv: _item_sort_key(kv[0]))]
    if excluded:
        lines += ["", "Not included (kept in the app only):"]
        lines += [f"- {arc} ({size / 1e6:.1f} MB) — {why}" for arc, size, why in excluded]
    manifest = "\n".join(lines) + "\n"
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.txt", manifest)
        for name in ("test-record.md", "test-record.json"):
            src = record_dir / name
            if src.is_file():
                zf.write(src, name)
        for arc, path in entries:
            kind = zipfile.ZIP_STORED if path.suffix.lower() in IMAGE_SUFFIXES | {".webm", ".zip"} \
                else zipfile.ZIP_DEFLATED
            zf.write(path, arc, compress_type=kind)
    return {"files": len(entries) + 3, "bytes": out_path.stat().st_size,
            "excluded": len(excluded), "screenshots": sum(1 for arc, _ in entries if "/shots/" in arc)}


def pack_name(task: dict) -> str:
    return f"{_safe_story(task.get('source_ref') or task.get('title', ''))}-Evidence-Pack-{_ymd(task.get('created_at', ''))}.zip"


# ── The run page's Reports listing ────────────────────────────────────────────

def reports_listing(task_id: str) -> dict[str, Any]:
    """What the Reports section shows before anything is generated: the artefacts
    available for this run, from its own records, with honest notes."""
    got = gather(task_id)
    summary = got["summary"]
    data = build_test_report(summary, got["record"], got["flow"], got["design"], got["filed"])
    entries, excluded = pack_plan(summary)
    multi = len(data["defects"]) > 1
    defects = [{"card_id": d["card_id"], "n": d["n"], "title": d["title"],
                "status_label": d["status_label"], "filed_key": d["filed_key"],
                "filename": defect_pdf_name(d, multi),
                "images": len(d["images"])} for d in data["defects"]]
    note = ""
    if not defects:
        note = ("No defects are recorded in the app for this run. Defects filed outside the app "
                "(for example on a staging board) are not recorded here and cannot be "
                "downloaded from this page.")
    return {
        "task": task_id, "story": data["story"],
        "test_evidence": {"filename": test_pdf_name(data), "cases": data["verdict"]["cases"],
                          "screenshots": data["screenshots"],
                          "verdict": data["verdict"]["label"]},
        "defects": defects, "defects_note": note,
        "evidence_pack": {"filename": pack_name(summary["task"]),
                          "files": len(entries), "excluded": len(excluded),
                          "screenshots": sum(1 for arc, _ in entries if "/shots/" in arc)},
    }
