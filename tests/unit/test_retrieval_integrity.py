"""Issue #21 — retrieval integrity: tokenization, fail-closed filters,
RRF order carried through, embedding-space guard."""

from __future__ import annotations

import pytest
from oapw.knowledge.keyword import matches_where, words
from oapw.knowledge.vector_store import SearchResult, fuse


def test_words_split_camel_and_merge_ticket_keys():
    w = words("isNightShiftEnabled")
    assert {"night", "shift", "enabled"} <= set(w)
    assert "abc123" in words("see ABC-123 for details")
    assert "night" in words("night_shift_enabled")


def test_matches_where_fails_closed_on_unknown_operators():
    assert matches_where({"n": 5}, {"n": {"$gt": 3}}) is False
    assert matches_where({"n": 5}, {"n": {"$eq": 5}}) is True
    assert matches_where({"n": 5}, {"n": 5}) is True


def _r(rid: str, distance: float) -> SearchResult:
    return SearchResult(id=rid, text=f"text {rid}", metadata={}, distance=distance)


def test_fuse_carries_rrf_rank_score():
    # b is second in both rankings → fused first, though its raw distance
    # in ranking 1 is worse than a's.
    fused = fuse([[_r("a", 0.1), _r("b", 0.9)], [_r("c", 0.1), _r("b", 0.2)]], top_k=3)
    assert [r.id for r in fused][0] == "b"
    assert fused[0].rank_score > fused[1].rank_score > 0


def test_embedding_space_guard_names_both_models():
    from oapw.knowledge.vector_store import KnowledgeStore, KnowledgeStoreUnavailable

    class Svc:
        model = "model-b"

    class Coll:
        name = "kb"
        metadata = {"embedding_model": "model-a"}

        def modify(self, metadata=None):
            raise AssertionError("must not modify on mismatch")

    store = KnowledgeStore(embedding_service=Svc())
    with pytest.raises(KnowledgeStoreUnavailable, match="model-a.*model-b|model-b.*model-a"):
        store._guard_embedding_space(Coll())
