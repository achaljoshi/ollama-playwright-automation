"""Evidence gate — zero-LLM checks before a result may reach the Reviewer (a hand-off check).

Refuses the mechanical faults that would otherwise waste a review:
  1. no criteria recorded at all;
  2. a passed/failed criterion that cites no evidence, or cites a file that is not in the bundle;
  3. an "unverified" criterion with no explanation;
  4. the bundle was produced on a different environment than the task's;
  5. something that looks like a secret survived in the bundle (JWT, bearer token, password value).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from oapw.team.evidence import EvidenceBundle

_SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),       # JWT
    re.compile(r"(?i)bearer\s+(?!\*\*\*)[A-Za-z0-9._~+/-]{16,}"),
    re.compile(r"(?i)\"?(password|passwd|client_secret)\"?\s*[:=]\s*\"(?!\*\*\*)[^\"]{3,}\""),
)


@dataclass
class GateResult:
    ok: bool
    problems: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return "; ".join(self.problems)


def check(evidence_dir: Path, task_env: str) -> GateResult:
    problems: list[str] = []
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
        elif verdict == "unverified" and not (c.get("explanation") or "").strip():
            problems.append(f"'{name}' is unverified with no explanation")

    for path in evidence_dir.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".txt", ".md"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if any(p.search(text) for p in _SECRET_PATTERNS):
                problems.append(f"possible secret left in {path.relative_to(evidence_dir)}")

    return GateResult(not problems, problems)
