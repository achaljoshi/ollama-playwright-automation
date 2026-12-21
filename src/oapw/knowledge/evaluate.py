"""Measure how well the knowledge base finds the right sources for a question.

The evaluation set is project data, kept outside the repository in the project's folder
(``~/.oapw/projects/<slug>/eval/questions.jsonl``), one JSON object a line:

    {"id": "q01",
     "question": "What happens to a user's access when their certificate expires?",
     "category": "factual",                 # factual | multi-hop | exact-term | out-of-scope
     "expected_answer": "Access is suspended the day after expiry.",
     "expected_sources": ["jira:ABC-123", "code:web:src/access/expiry.ts"],
     "source": "",                          # optional: search one source only (jira, code, confluence…)
     "notes": ""}

An expected source matches a retrieved entry when the entry's ID equals it or starts with it followed by
``#``, ``:`` or ``/`` — so ``code:web:src/access/expiry.ts`` matches every chunk of that file,
``code:web:src/access`` every file in that folder, and a ticket or page matches its own entry. Out-of-scope questions have no expected sources: the right result is nothing.

Retrieval metrics (no model needed), at cut-off k:
  hit rate      a question counts when any expected source is in the top k
  precision@k   retrieved entries in the top k that match an expected source, divided by k
  recall@k      expected sources found in the top k, divided by the number expected
  MRR           1 / rank of the first matching entry (0 when none)
  nDCG@k        binary gain for the first entry matching each expected source, log-discounted
  refusal       out-of-scope only: nothing came back above the retriever's threshold

Answer metrics (faithfulness, correctness, refusals in the answer) need a judge model and are added
once a capable model is configured.

Results are saved under ``eval/results/<time>-<label>.json``; ``compare`` prints a baseline against
a later run, per metric, with the change.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CATEGORIES = ("factual", "multi-hop", "exact-term", "out-of-scope")
METRICS = ("hit_rate", "precision", "source_precision", "recall", "mrr", "ndcg")


@dataclass
class Question:
    id: str
    question: str
    category: str
    expected_answer: str = ""
    expected_sources: list[str] = field(default_factory=list)
    source: str = ""
    notes: str = ""
    # Issue #23: held-out questions are reported separately and must never
    # be used for tuning — the split is part of the question record.
    held_out: bool = False


@dataclass
class Hit:
    id: str
    score: float
    source: str


Retriever = Callable[[Question, int], Awaitable[list[Hit]]]


def load(path: Path) -> list[Question]:
    out: list[Question] = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name} line {n}: not valid JSON ({exc.msg})") from exc
        q = Question(**{k: raw[k] for k in Question.__dataclass_fields__ if k in raw})
        if not q.id or not q.question:
            raise ValueError(f"{path.name} line {n}: id and question are required")
        if q.category not in CATEGORIES:
            raise ValueError(f"{path.name} line {n}: category must be one of {', '.join(CATEGORIES)}")
        if q.category != "out-of-scope" and not q.expected_sources:
            raise ValueError(f"{path.name} line {n}: expected_sources is empty (only out-of-scope may be)")
        out.append(q)
    ids = [q.id for q in out]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path.name}: question ids repeat")
    return out


def matches(entry_id: str, expected: str) -> bool:
    return entry_id == expected or any(entry_id.startswith(expected + sep) for sep in ("#", ":", "/"))


def score_question(q: Question, hits: list[Hit], k: int) -> dict[str, Any]:
    """Retrieval metrics for one question at cut-off k."""
    top = hits[:k]
    if q.category == "out-of-scope":
        return {"refusal": 1.0 if not top else 0.0, "returned": len(top)}
    found: set[str] = set()
    relevant_ranks: list[int] = []
    dcg = 0.0
    for rank, h in enumerate(top, 1):
        which = [e for e in q.expected_sources if matches(h.id, e)]
        if not which:
            continue
        relevant_ranks.append(rank)
        new = [e for e in which if e not in found]
        if new:
            # Issue #23: credit EVERY expected source this entry matches —
            # overlapping prefixes (a folder and a file inside it) are both
            # found by the one entry. Crediting only new[0] undercounted
            # recall (0.5 where 1.0 was correct).
            found.update(new)
            dcg += len(new) / math.log2(rank + 1)
    ideal = sum(1.0 / math.log2(r + 1) for r in range(1, min(k, len(q.expected_sources)) + 1))
    retrieved_kinds = {h.source for h in top if h.source}
    expected_kinds = {e.split(":")[0] for e in q.expected_sources}
    return {
        "hit_rate": 1.0 if relevant_ranks else 0.0,
        "precision": len(relevant_ranks) / k,
        # Source-level precision: of the distinct sources retrieved, how
        # many were expected at all (chunk counting inflates chunked setups).
        "source_precision": (len(retrieved_kinds & expected_kinds) / len(retrieved_kinds)
                             if retrieved_kinds else 0.0),
        "recall": len(found) / len(q.expected_sources),
        "mrr": 1.0 / relevant_ranks[0] if relevant_ranks else 0.0,
        "ndcg": min(1.0, dcg / ideal) if ideal else 0.0,
        "missing": [e for e in q.expected_sources if e not in found],
    }


def _bootstrap_ci(values: list[float], seed: int = 42, rounds: int = 1000) -> tuple[float, float]:
    """95% bootstrap confidence interval for a mean (issue #23)."""
    import random
    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(rounds))
    return (means[int(0.025 * rounds)], means[min(rounds - 1, int(0.975 * rounds))])


def summarise(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Mean of each metric: over all answerable questions, per category, and the refusal rate."""
    out: dict[str, dict[str, float]] = {}
    groups: dict[str, list[dict[str, Any]]] = {"all": [r for r in rows if r["category"] != "out-of-scope"]}
    for c in CATEGORIES:
        groups[c] = [r for r in rows if r["category"] == c]
    held = [r for r in rows if r.get("held_out") and r["category"] != "out-of-scope"]
    if held:
        groups["held_out"] = held   # reported separately, never tuned on (issue #23)
    for name, group in groups.items():
        if not group:
            continue
        if name == "out-of-scope":
            out[name] = {"refusal": sum(r["metrics"]["refusal"] for r in group) / len(group), "n": len(group)}
        else:
            out[name] = {m: sum(r["metrics"][m] for r in group) / len(group) for m in METRICS}
            out[name]["n"] = len(group)
            if name == "all":
                for m in METRICS:
                    lo, hi = _bootstrap_ci([r["metrics"][m] for r in group])
                    out[name][f"{m}_ci95"] = (round(lo, 4), round(hi, 4))  # type: ignore[assignment]
    return out


async def run(questions: list[Question], retrieve: Retriever, k: int = 5) -> dict[str, Any]:
    rows = []
    for q in questions:
        hits = await retrieve(q, k)
        rows.append({"id": q.id, "category": q.category, "question": q.question, "held_out": q.held_out,
                     "retrieved": [asdict(h) for h in hits[:k]], "metrics": score_question(q, hits, k)})
    return {"k": k, "summary": summarise(rows), "questions": rows}


def default_retriever(top_k_scale: int = 1, mode: str = "agents") -> Retriever:
    """The retriever the agents use (``mode="agents"``) or Ask the KB uses (``"ask"``: its threshold)."""
    async def retrieve(q: Question, k: int) -> list[Hit]:
        from oapw.knowledge.rag import get_rag_retriever
        snippets = await get_rag_retriever().retrieve(q.question, source=q.source or None, top_k=k * top_k_scale,
                                                      answer=mode == "ask")
        return [Hit(s.id, round(s.score, 4), s.source) for s in snippets]
    return retrieve


def eval_dir(project: Any) -> Path:
    path = Path(project.folder) / "eval"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save(result: dict[str, Any], folder: Path, label: str, config: dict[str, Any]) -> Path:
    out = folder / "results"
    out.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out / f"{stamp}-{label}.json"
    path.write_text(json.dumps({"label": label, "when": stamp, "config": config, **result}, indent=1))
    return path


def compare(base: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str, float, float, float]]:
    """(group, metric, baseline, new, change) for every metric both runs have."""
    rows = []
    for group, metrics in base["summary"].items():
        other = new["summary"].get(group, {})
        for m, v in metrics.items():
            if m == "n" or m not in other:
                continue
            if not isinstance(v, (int, float)) or not isinstance(other[m], (int, float)):
                continue   # e.g. *_ci95 interval tuples are reported, not diffed
            rows.append((group, m, v, other[m], other[m] - v))
    return rows
