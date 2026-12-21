"""Evidence Reviewer — a fresh judge that sees raw evidence, never the tester's own explanation.

The Reviewer judges the work against the acceptance criteria, not against the
builder's account of it; and a pass is not trusted until it is shown that it could have failed.

  * deterministic criteria keep their verdict only when their compared values
    spot-recompute cleanly (expected vs actual, and against the cited HTTP
    evidence); a contradiction downgrades the criterion to unverified;
  * a deterministic label with no compared values recorded earns nothing: the
    criterion is re-judged from the raw evidence like a model-judged one;
  * model-judged criteria are re-judged from the raw evidence files on the judge model;
  * can-fail check: a model "pass" is re-asked with the opposite claim; if the evidence also
    "passes" the opposite, the pass is not trustworthy and becomes unverified.
"""

from __future__ import annotations

import json
from pathlib import Path

import oapw.prompts as prompts
from oapw.team import board
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import CONFIDENCE_FLOOR
from oapw.team.agents.models import ReviewJudgment
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import as_data

_TEXT_SUFFIXES = (".txt", ".json")


def raw_evidence(directory: Path, refs: list[str], per_file: int = 2500, total: int = 7000) -> str:
    parts: list[str] = []
    for ref in refs:
        path = directory / ref
        if not path.exists():
            continue
        if path.suffix in _TEXT_SUFFIXES:
            parts.append(f"--- {ref}\n{path.read_text(encoding='utf-8', errors='replace')[:per_file]}")
        else:
            parts.append(f"--- {ref} (screenshot exists; not readable as text)")
    console = directory / "console.txt"
    if console.exists():
        parts.append(f"--- console errors\n{console.read_text(encoding='utf-8')[:1200]}")
    return "\n\n".join(parts)[:total]


@register
class Reviewer(QaAgent):
    name = "reviewer"
    description = "Fresh-context judge of every result from raw evidence, with a can-fail check"
    reviewable = False

    async def _ask(self, ctx: AgentContext, criterion: str, evidence: str, kb: str) -> ReviewJudgment:
        from oapw.team import lessons
        try:
            examples = lessons.as_prompt(lessons.similar(criterion, evidence))
        except Exception:
            examples = ""
        prompt = prompts.render("team_review.j2", criterion=criterion,
                                evidence=as_data("evidence", evidence, 7000), kb_context=kb,
                                lessons=as_data("owner-decisions", examples, 1500) if examples else "")
        try:
            j = await ctx.llm.structured(prompt, ReviewJudgment)
        except Exception as exc:
            return ReviewJudgment(verdict="unverified", classification="unclear", explanation=f"review failed: {exc}")
        j = j.model_copy(update={
            "model": getattr(ctx.llm, "last_model", ""),
            "downgraded": bool(getattr(ctx.llm, "last_downgraded", False)),
        })
        if j.verdict != "unverified" and j.confidence < CONFIDENCE_FLOOR:
            # The classification falls with the verdict (issue #14): a
            # low-confidence "real_bug" must not survive as a bug claim.
            j = j.model_copy(update={"verdict": "unverified", "classification": "unclear",
                                     "explanation": f"low confidence: {j.explanation}"})
        return j

    async def run(self, ctx: AgentContext) -> AgentResult:
        target = board.get_item(ctx.item.spec["target"])
        directory = Path(ctx.item.spec["evidence_dir"])
        data = EvidenceBundle.load(directory)
        reviewed: list[dict] = []

        for c in data.get("criteria", []):
            criterion, refs = c["criterion"], c.get("evidence", [])
            evidence = raw_evidence(directory, refs)
            entry = {"criterion": criterion, "tester_verdict": c["verdict"], "method": c.get("method", "llm"),
                     "evidence": refs, "kb_refs": c.get("kb_refs", []),
                     "expected": c.get("expected", ""), "actual": c.get("actual", "")}

            if c.get("method") == "deterministic" and c.get("expected") and c.get("actual"):
                from oapw.team import gates
                problem = gates.deterministic_problem(c, directory)
                if problem:
                    entry.update(verdict="unverified", classification="unclear",
                                 explanation=f"deterministic claim does not recompute: {problem}")
                else:
                    entry["verdict"] = c["verdict"]
                    entry["classification"] = "none"
                    entry["explanation"] = (f"spot-recomputed: expected '{c['expected']}', "
                                            f"actual '{c['actual']}'")
                    if c["verdict"] == "failed":
                        j = await self._ask(ctx, criterion, evidence, "")
                        entry["classification"] = j.classification if j.classification != "none" else "unclear"
                        entry["explanation"] = j.explanation
            elif not evidence:
                entry.update(verdict="unverified", classification="unclear",
                             explanation=c.get("explanation", "") or "no readable evidence")
            elif refs and not any((directory / r).suffix in _TEXT_SUFFIXES and (directory / r).exists()
                                  for r in refs) and not (directory / "console.txt").exists():
                # Screenshot-only evidence (issue #14): a text judge cannot
                # read images; passing or failing from them is blind judging.
                entry.update(verdict="unverified", classification="unclear",
                             explanation="screenshot-only evidence: not readable as text, "
                                         "so this criterion cannot be re-judged from evidence")
            else:
                kb = await ctx.kb(criterion, top_k=3)
                j = await self._ask(ctx, criterion, evidence, kb)
                entry.update(verdict=j.verdict, classification=j.classification, explanation=j.explanation)
                if c.get("method") == "deterministic":
                    # No compared values were recorded, so the label earned nothing:
                    # this verdict was judged from evidence, and is recorded as such.
                    entry["method"] = "llm"
                    entry["explanation"] = ("deterministic claim carried no compared values; re-judged from "
                                            f"evidence. {j.explanation}")
                if j.verdict == "passed":
                    neg = await self._ask(ctx, f"The opposite is true: it is NOT the case that {criterion}", evidence, kb)
                    if neg.verdict == "passed":
                        entry.update(verdict="unverified", classification="unclear",
                                     explanation="can-fail check: the same evidence also 'supports' the opposite "
                                                 f"claim, so this pass cannot be trusted. ({j.explanation})")
                elif j.verdict == "failed":
                    # Symmetric probe (issue #14): if the evidence supports
                    # neither the claim nor its opposite, the failure is as
                    # untrustworthy as a vacuous pass.
                    neg = await self._ask(ctx, f"The opposite is true: it is NOT the case that {criterion}", evidence, kb)
                    if neg.verdict == "failed":
                        entry.update(verdict="unverified", classification="unclear",
                                     explanation="can-fail check: the evidence supports neither the claim nor "
                                                 f"its opposite, so this failure cannot be trusted. ({j.explanation})")
            reviewed.append(entry)

        review_ref = ctx.evidence.json("review", {"target": target.id if target else "", "criteria": reviewed})
        for e in reviewed:
            ctx.evidence.record(e["criterion"], e["verdict"], [review_ref], e.get("explanation", "") or "kept",
                                kb_refs=e["kb_refs"], method=e["method"],
                                expected=e.get("expected", ""), actual=e.get("actual", ""))
        verdict = ctx.evidence.overall
        counts = {v: sum(1 for e in reviewed if e["verdict"] == v) for v in ("passed", "failed", "unverified")}
        bugs = [e["criterion"] for e in reviewed if e.get("classification") == "real_bug"]
        summary = f"{counts['passed']} passed, {counts['failed']} failed, {counts['unverified']} unverified"
        if bugs:
            summary += f"; likely bug: {bugs[0][:80]}"
        return AgentResult(verdict=verdict, summary=summary,
                           data={"criteria": reviewed, "likely_bugs": bugs, "counts": counts})


def review_of(item_id: str) -> dict:
    """The reviewer's per-criterion record for an item (for reports and the web page)."""
    for it in board.list_items(board.get_item(item_id).task_id):  # type: ignore[union-attr]
        if it.agent_type == "reviewer" and it.spec.get("target") == item_id and it.evidence_dir:
            path = Path(it.evidence_dir) / "data" / "review.json"
            if path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
    return {}
