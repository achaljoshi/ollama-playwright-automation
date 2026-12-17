"""Evidence gate — zero-LLM checks before a result may reach the Reviewer (a hand-off check).

Refuses the mechanical faults that would otherwise waste a review:
  1. no criteria recorded at all;
  2. a passed/failed criterion that cites no evidence, or cites a file that is not in the bundle;
  3. an "unverified" criterion with no explanation;
  4. the bundle was produced on a different environment than the task's;
  5. something that looks like a secret survived in the bundle (JWT, bearer credentials, password value);
  6. a "deterministic" verdict whose compared values contradict it, or contradict the cited
     HTTP evidence — a deterministic claim is verified, never taken on the agent's word.

The gate also recomputes the overall verdict from the criteria themselves, so the
dispatcher can reconcile it with the agent's claimed verdict: a pass must be
earned by the evidence, not declared over it. Deterministic criteria that carry
no compared values at all are flagged as warnings (the Reviewer re-judges them;
nothing may treat the label alone as proof).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oapw.team.evidence import EvidenceBundle, overall_verdict

_SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),       # JWT
    re.compile(r"(?i)bearer\s+(?!\*\*\*)[A-Za-z0-9._~+/-]{16,}"),
    re.compile(r"(?i)\"?(password|passwd|client_secret)\"?\s*[:=]\s*\"(?!\*\*\*)[^\"]{3,}\""),
)

_VALUE_HINT = re.compile(r"\d|['\"][^'\"]+['\"]|(?i:\b(?:expected|got|actual|observed|returned)\b)|==")


@dataclass
class GateResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    overall: str = "unverified"      # recomputed from the criteria, for verdict reconciliation
    warnings: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return "; ".join(self.problems)


def _number(text: str) -> float | None:
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


def values_match(expected: str, actual: str) -> bool:
    """Do two compared values agree? Handles numbers, status-code sets, bounds and plain text."""
    exp, act = str(expected).strip(), str(actual).strip()
    for op in ("<=", ">=", "<", ">"):
        if exp.startswith(op):
            bound, got = _number(exp[len(op):]), _number(act)
            if bound is None or got is None:
                return False
            return {"<=": got <= bound, ">=": got >= bound, "<": got < bound, ">": got > bound}[op]
    exp_num, act_num = _number(exp), _number(act)
    if exp_num is not None and act_num is not None:
        return exp_num == act_num
    if re.fullmatch(r"[\[\]0-9,\s]+", exp or ""):
        codes = {int(n) for n in re.findall(r"-?\d+", exp)}
        got_int = _number(act)
        if codes and got_int is not None and float(got_int).is_integer():
            return int(got_int) in codes
    return exp.casefold() == act.casefold()


def _http_statuses(criterion: dict[str, Any], evidence_dir: Path) -> list[int]:
    statuses: list[int] = []
    for ref in criterion.get("evidence") or []:
        path = evidence_dir / str(ref)
        if path.suffix == ".json" and path.exists():
            try:
                status = json.loads(path.read_text(encoding="utf-8")).get("status")
            except Exception:
                continue
            if isinstance(status, int):
                statuses.append(status)
    return statuses


def deterministic_problem(criterion: dict[str, Any], evidence_dir: Path) -> str | None:
    """Why a deterministic verdict contradicts its own compared values or cited HTTP evidence."""
    verdict = criterion.get("verdict")
    if verdict not in ("passed", "failed"):
        return None
    expected, actual = str(criterion.get("expected") or ""), str(criterion.get("actual") or "")
    if expected and actual:
        match = values_match(expected, actual)
        if verdict == "passed" and not match:
            return f"claims deterministic passed but expected '{expected}' != actual '{actual}'"
        if verdict == "failed" and match:
            return f"claims deterministic failed but expected '{expected}' == actual '{actual}'"
    statuses = _http_statuses(criterion, evidence_dir)
    if statuses and expected:
        codes = {int(n) for n in re.findall(r"-?\d+", expected)} if re.fullmatch(r"[\[\]0-9,\s]+", expected) else set()
        if codes:
            if verdict == "passed" and not any(s in codes for s in statuses):
                return f"claims deterministic passed but cited HTTP evidence has status {statuses}, expected {sorted(codes)}"
            if verdict == "failed" and all(s in codes for s in statuses):
                return f"claims deterministic failed but cited HTTP evidence has status {statuses}, expected {sorted(codes)}"
        actual_num = _number(actual)
        if actual_num is not None and float(actual_num).is_integer() and int(actual_num) not in statuses:
            return f"actual '{actual}' does not match the cited HTTP evidence status {statuses}"
    return None


def deterministic_supported(criterion: dict[str, Any]) -> bool:
    """A deterministic claim carries compared values (structured, or plainly in its explanation)."""
    if str(criterion.get("expected") or "") and str(criterion.get("actual") or ""):
        return True
    return bool(_VALUE_HINT.search(str(criterion.get("explanation") or "")))


def check(evidence_dir: Path, task_env: str) -> GateResult:
    problems: list[str] = []
    warnings: list[str] = []
    try:
        data = EvidenceBundle.load(evidence_dir)
    except FileNotFoundError:
        return GateResult(False, ["no evidence.json in the bundle"])

    if data.get("env") != task_env:
        problems.append(f"evidence env '{data.get('env')}' does not match the task env '{task_env}'")

    criteria = data.get("criteria") or []
    if not criteria:
        problems.append("no criteria were recorded")
    for c in criteria:
        name = (c.get("criterion") or "?")[:60]
        verdict = c.get("verdict")
        refs = c.get("evidence") or []
        if verdict in ("passed", "failed"):
            if not refs:
                problems.append(f"'{name}' is {verdict} but cites no evidence")
            for ref in refs:
                if not (evidence_dir / ref).exists():
                    problems.append(f"'{name}' cites missing file {ref}")
            if c.get("method") == "deterministic":
                problem = deterministic_problem(c, evidence_dir)
                if problem:
                    problems.append(f"'{name}' {problem}")
                elif not deterministic_supported(c):
                    warnings.append(f"'{name}' claims deterministic {verdict} with no compared values recorded")
        elif verdict == "unverified" and not (c.get("explanation") or "").strip():
            problems.append(f"'{name}' is unverified with no explanation")

    for path in evidence_dir.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".txt", ".md"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if any(p.search(text) for p in _SECRET_PATTERNS):
                problems.append(f"possible secret left in {path.relative_to(evidence_dir)}")

    overall = overall_verdict(c.get("verdict") for c in criteria)
    return GateResult(not problems, problems, overall=overall, warnings=warnings)
