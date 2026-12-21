"""Evidence bundles — what a verdict rests on (reading source is not proof).

One folder per work item attempt under ``.oapw/team/evidence/<item>/a<attempt>/``:

    evidence.json      env, agent, per-criterion verdicts with the evidence they cite, notes, blocked requests
    shots/*.png        screenshots
    http/*.json        request/response pairs, secrets and PII masked at write time
    console.txt        browser console errors and failed requests

A criterion marked passed or failed must cite at least one file in the bundle; "unverified" is an
honest result and needs only an explanation.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from oapw.team.ledger import mask, mask_keep_lines
from oapw.team.store import evidence_root, now

if TYPE_CHECKING:
    from playwright.async_api import Page

CRITERION_VERDICTS = ("passed", "failed", "unverified")


@dataclass
class CriterionResult:
    criterion: str
    verdict: str
    evidence: list[str] = field(default_factory=list)
    explanation: str = ""
    kb_refs: list[str] = field(default_factory=list)   # titles/ids of the KB docs the expectation came from
    method: str = "llm"                                # "deterministic" (code compared values) or "llm"
    expected: str = ""                                 # deterministic checks: the value code expected
    actual: str = ""                                   # deterministic checks: the value code observed


def overall_verdict(verdicts: Any) -> str:
    """The rollup of per-criterion verdicts: failed beats unverified beats passed."""
    seen = set(verdicts)
    if not seen:
        return "unverified"
    if "failed" in seen:
        return "failed"
    if seen == {"passed"}:
        return "passed"
    return "unverified"


def _mask_pii(text: str) -> str:
    try:
        from oapw.security.pii import get_pii_masker
        return get_pii_masker().mask(text)
    except Exception:
        return text


def _safe_name(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_")[:limit] or "item"


class EvidenceBundle:
    def __init__(self, item_id: str, attempt: int, env: str, agent: str) -> None:
        self.dir = evidence_root() / item_id / f"a{attempt}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.env = env
        self.agent = agent
        self.criteria: list[CriterionResult] = []
        self.notes: list[str] = []
        self.blocked_requests: list[str] = []
        self._http_n = 0
        self._console: list[str] = []

    # ── Collecting ────────────────────────────────────────────────────────────

    async def screenshot(self, page: Page, name: str, full_page: bool = False) -> str:
        shots = self.dir / "shots"
        shots.mkdir(exist_ok=True)
        rel = f"shots/{len(list(shots.glob('*.png'))) + 1:02d}_{_safe_name(name)}.png"
        await page.screenshot(path=str(self.dir / rel), full_page=full_page)
        return rel

    def add_file(self, src: Path, subdir: str = "files") -> str:
        (self.dir / subdir).mkdir(exist_ok=True)
        rel = f"{subdir}/{src.name}"
        # Issue #20: text evidence passes through the same redactor as every
        # other sink; only binary payloads are copied byte-for-byte.
        if src.suffix.lower() in (".json", ".txt", ".md", ".log", ".html", ".xml", ".csv", ".tsv"):
            content = src.read_text(encoding="utf-8", errors="ignore")
            (self.dir / rel).write_text(_mask_pii(mask_keep_lines(content)), encoding="utf-8")
        else:
            shutil.copyfile(src, self.dir / rel)
        return rel

    def http(
        self,
        method: str,
        url: str,
        status: int,
        request_body: Any = None,
        response_body: Any = None,
        elapsed_ms: float | None = None,
    ) -> str:
        self._http_n += 1
        (self.dir / "http").mkdir(exist_ok=True)
        rel = f"http/{self._http_n:03d}_{method.upper()}.json"

        def clean(value: Any) -> Any:
            if value is None:
                return None
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            return _mask_pii(mask_keep_lines(text[:20000]))

        record = {
            "method": method.upper(), "url": mask(url), "status": status,
            "elapsed_ms": elapsed_ms, "request": clean(request_body), "response": clean(response_body),
            "at": now(),
        }
        (self.dir / rel).write_text(json.dumps(record, indent=1), encoding="utf-8")
        return rel

    def text(self, name: str, content: str, subdir: str = "pages") -> str:
        """Save a text snapshot (page text, a design, a review) and return its path in the bundle."""
        folder = self.dir / subdir
        folder.mkdir(exist_ok=True)
        rel = f"{subdir}/{len(list(folder.iterdir())) + 1:02d}_{_safe_name(name)}.txt"
        (self.dir / rel).write_text(_mask_pii(mask_keep_lines(content))[:60000], encoding="utf-8")
        return rel

    def json(self, name: str, data: Any) -> str:
        (self.dir / "data").mkdir(exist_ok=True)
        rel = f"data/{_safe_name(name)}.json"
        (self.dir / rel).write_text(
            _mask_pii(mask_keep_lines(json.dumps(data, indent=1, default=str))), encoding="utf-8")
        return rel

    def console(self, line: str) -> None:
        self._console.append(_mask_pii(mask(line))[:1000])

    def note(self, text: str) -> None:
        self.notes.append(_mask_pii(mask_keep_lines(text))[:2000])

    def record(
        self,
        criterion: str,
        verdict: str,
        evidence: list[str] | None = None,
        explanation: str = "",
        kb_refs: list[str] | None = None,
        method: str = "llm",
        expected: str = "",
        actual: str = "",
    ) -> CriterionResult:
        if verdict not in CRITERION_VERDICTS:
            raise ValueError(f"verdict must be one of {CRITERION_VERDICTS}")
        result = CriterionResult(criterion, verdict, list(evidence or []), explanation[:2000],
                                 list(kb_refs or []), method, str(expected)[:500], str(actual)[:500])
        self.criteria.append(result)
        return result

    # ── Persisting ────────────────────────────────────────────────────────────

    def save(self) -> Path:
        if self._console:
            (self.dir / "console.txt").write_text("\n".join(self._console), encoding="utf-8")
        data = {
            "env": self.env,
            "agent": self.agent,
            "saved_at": now(),
            "criteria": [asdict(c) for c in self.criteria],
            "notes": self.notes,
            "blocked_requests": self.blocked_requests,
            "has_console": bool(self._console),
        }
        path = self.dir / "evidence.json"
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        return path

    @staticmethod
    def load(directory: Path) -> dict[str, Any]:
        return json.loads((directory / "evidence.json").read_text(encoding="utf-8"))

    @property
    def overall(self) -> str:
        return overall_verdict(c.verdict for c in self.criteria)
