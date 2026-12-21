"""Issue #23 — evaluation trustworthiness: recall crediting, source-level
precision, bootstrap CIs, held-out split."""

from __future__ import annotations

from oapw.knowledge.evaluate import Hit, Question, score_question, summarise


def test_overlapping_prefixes_recall_is_one():
    q = Question(id="q1", question="?", category="factual",
                 expected_sources=["code:web:src/access", "code:web:src/access/expiry.ts"])
    hits = [Hit(id="code:web:src/access/expiry.ts#0", score=0.9, source="code")]
    m = score_question(q, hits, k=5)
    assert m["recall"] == 1.0
    assert m["missing"] == []
    assert m["ndcg"] <= 1.0


def test_source_precision_counts_distinct_sources():
    q = Question(id="q2", question="?", category="factual", expected_sources=["jira:ABC-1"])
    hits = [Hit(id="jira:ABC-1", score=0.9, source="jira"),
            Hit(id="code:web:x.ts", score=0.8, source="code"),
            Hit(id="code:web:y.ts", score=0.7, source="code")]
    m = score_question(q, hits, k=5)
    assert m["source_precision"] == 0.5
    assert m["precision"] == 1 / 5


def test_summarise_reports_ci_and_held_out():
    def row(qid, held, recall):
        return {"id": qid, "category": "factual", "held_out": held,
                "metrics": {"hit_rate": 1.0, "precision": 0.5, "source_precision": 1.0,
                            "recall": recall, "mrr": 1.0, "ndcg": 1.0, "missing": []}}
    rows = [row(f"q{i}", False, 1.0) for i in range(6)] + [row("h1", True, 0.0)]
    summary = summarise(rows)
    lo, hi = summary["all"]["recall_ci95"]
    assert lo <= summary["all"]["recall"] <= hi
    assert summary["held_out"]["recall"] == 0.0 and summary["held_out"]["n"] == 1
