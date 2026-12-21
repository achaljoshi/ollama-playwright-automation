"""Issue #22 — chunking boundaries, undated trust, config robustness,
Ask citation verification."""

from __future__ import annotations

from oapw.knowledge import rag_config
from oapw.knowledge.documents import chunk_text
from oapw.knowledge.rag import staleness
from oapw.team.ask import _check_citations


def test_chunk_text_never_splits_mid_word():
    text = " ".join(f"word{i}" for i in range(400))
    chunks = chunk_text(text, size=200, overlap=20)
    assert len(chunks) > 1
    for c in chunks:
        assert not c.startswith("ord") and not c.endswith("wor")


def test_undated_documents_are_not_fully_trusted():
    assert staleness({}) == 0.95
    import datetime as dt
    assert staleness({"last_modified": dt.date.today().isoformat()}) == 1.0


def test_bad_env_value_warns_and_falls_back(monkeypatch, tmp_path):
    rag_config.reset()   # drop the conftest process overrides for this check
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))   # isolate from real settings.json
    monkeypatch.setenv("OAPW_RAG_RERANK", "banana")
    monkeypatch.setenv("OAPW_RAG_MIN_SCORE", "0.42")
    cfg = rag_config.get()
    assert cfg.rerank is True          # default kept, no raise
    assert cfg.min_score == 0.42      # the good key still applied


def test_citation_check_removes_out_of_range_markers():
    cleaned, bad = _check_citations("Done [1] and dusted [9] plus [0].", 3)
    assert bad == [9, 0]
    assert "[1]" in cleaned and "[9]" not in cleaned and "[0]" not in cleaned
    cleaned2, bad2 = _check_citations("All cited [2].", 3)
    assert bad2 == [] and cleaned2 == "All cited [2]."
