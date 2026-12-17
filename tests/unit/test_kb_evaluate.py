"""Retrieval evaluation: the question file, matching, metrics, summaries and comparisons."""

from __future__ import annotations

import json
import math

import pytest
from oapw.knowledge import evaluate
from oapw.knowledge.evaluate import Hit, Question


def _q(**kw):
    base = {"id": "q1", "question": "What is the note limit?", "category": "factual",
            "expected_sources": ["jira:ABC-1", "code:web:src/notes.ts"]}
    return Question(**{**base, **kw})


def test_matching_takes_whole_entries_and_files():
    assert evaluate.matches("jira:ABC-1", "jira:ABC-1")
    assert not evaluate.matches("jira:ABC-10", "jira:ABC-1")
    assert evaluate.matches("code:web:src/notes.ts#Notes.save()", "code:web:src/notes.ts")
    assert not evaluate.matches("code:web:src/notes.tsx#x()", "code:web:src/notes.ts")
    assert evaluate.matches("code:web:src/notes/save.ts#x()", "code:web:src/notes")
    assert not evaluate.matches("code:web:src/notesheet.ts#x()", "code:web:src/notes")


def test_metrics_for_one_question():
    hits = [Hit("jira:ABC-9", 0.6, "jira"), Hit("code:web:src/notes.ts#a()", 0.5, "code"),
            Hit("code:web:src/notes.ts#b()", 0.5, "code"), Hit("jira:ABC-1", 0.4, "jira"), Hit("x", 0.1, "jira")]
    m = evaluate.score_question(_q(), hits, k=5)
    assert m["hit_rate"] == 1.0
    assert m["precision"] == pytest.approx(3 / 5)          # three matching entries in the top 5
    assert m["recall"] == 1.0
    assert m["mrr"] == pytest.approx(1 / 2)
    ideal = 1 + 1 / math.log2(3)
    assert m["ndcg"] == pytest.approx((1 / math.log2(3) + 1 / math.log2(5)) / ideal)
    assert m["missing"] == []
    short = evaluate.score_question(_q(), hits, k=2)
    assert short["recall"] == 0.5 and short["missing"] == ["jira:ABC-1"]


def test_nothing_found_and_out_of_scope():
    m = evaluate.score_question(_q(), [Hit("jira:ZZZ-1", 0.5, "jira")], k=5)
    assert m["hit_rate"] == m["mrr"] == m["ndcg"] == m["recall"] == 0.0
    oos = _q(category="out-of-scope", expected_sources=[])
    assert evaluate.score_question(oos, [], k=5)["refusal"] == 1.0
    assert evaluate.score_question(oos, [Hit("jira:ABC-1", 0.31, "jira")], k=5)["refusal"] == 0.0


def test_question_file_is_checked(tmp_path):
    path = tmp_path / "questions.jsonl"
    good = {"id": "q1", "question": "Limit?", "category": "exact-term", "expected_sources": ["jira:ABC-1"]}
    path.write_text("// comment\n" + json.dumps(good) + "\n\n"
                    + json.dumps({"id": "q2", "question": "Weather?", "category": "out-of-scope"}) + "\n")
    assert [q.id for q in evaluate.load(path)] == ["q1", "q2"]
    for bad, why in [({**good, "category": "other"}, "category"), ({**good, "expected_sources": []}, "expected_sources"),
                     ({**good, "question": ""}, "required")]:
        path.write_text(json.dumps(bad) + "\n")
        with pytest.raises(ValueError, match=why):
            evaluate.load(path)
    path.write_text(json.dumps(good) + "\n" + json.dumps(good) + "\n")
    with pytest.raises(ValueError, match="repeat"):
        evaluate.load(path)


async def test_run_summary_save_and_compare(tmp_path):
    qs = [_q(), _q(id="q2", category="exact-term", expected_sources=["jira:ABC-2"]),
          _q(id="q3", category="out-of-scope", expected_sources=[])]
    answers = {"q1": [Hit("jira:ABC-1", 0.5, "jira")], "q2": [], "q3": []}

    async def retrieve(q, k):
        return answers[q.id]

    base = await evaluate.run(qs, retrieve, k=3)
    assert base["summary"]["all"]["n"] == 2 and base["summary"]["all"]["hit_rate"] == 0.5
    assert base["summary"]["out-of-scope"] == {"refusal": 1.0, "n": 1}
    answers["q2"] = [Hit("jira:ABC-2", 0.5, "jira")]
    new = await evaluate.run(qs, retrieve, k=3)
    rows = {(g, m): d for g, m, _, _, d in evaluate.compare(base, new)}
    assert rows[("all", "hit_rate")] == 0.5 and rows[("out-of-scope", "refusal")] == 0.0
    saved = evaluate.save(new, tmp_path, "after", {"k": 3})
    assert saved.name.endswith("-after.json") and json.loads(saved.read_text())["config"] == {"k": 3}
