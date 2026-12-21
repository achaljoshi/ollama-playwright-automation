"""Issue #26 — healing/visual/factory honesty: parent context scored,
no semantics-changing synonyms, dimension changes fail, reserved domains,
published test PANs."""

from __future__ import annotations

import pytest
from oapw.healing.fingerprint import (
    ElementFingerprint,
    fingerprint_from_element,
    fingerprint_similarity,
)


def _btn(parent: str) -> ElementFingerprint:
    return ElementFingerprint(role="button", name="Delete", text="Delete",
                              tag="button", parent_text=parent)


def test_parent_context_distinguishes_identical_buttons():
    same = fingerprint_similarity(_btn("Order 123"), _btn("Order 123"))
    diff = fingerprint_similarity(_btn("Order 123"), _btn("Order 999"))
    assert same == 1.0 and diff < same


def test_from_element_populates_parent_context():
    fp = fingerprint_from_element({"tag": "button", "text": "Save",
                                   "parent_role": "row", "parent_text": "Invoice 7"})
    assert fp.parent_role == "row" and fp.parent_text == "Invoice 7"


def test_synonyms_do_not_change_semantics():
    from oapw.healing.strategies import RoleTextStrategy
    assert "continue" not in RoleTextStrategy._SYNONYMS["submit"]
    assert "next" not in RoleTextStrategy._SYNONYMS["submit"]
    assert "back" not in RoleTextStrategy._SYNONYMS["cancel"]


def test_visual_dimension_mismatch_is_full_diff(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    from oapw.verification.visual import _compute_diff
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    Image.new("RGB", (10, 10), "white").save(a)
    Image.new("RGB", (20, 10), "white").save(b)
    ratio, _ = _compute_diff(a, b, "x", tmp_path)
    assert ratio == 1.0


def test_factory_domains_are_reserved_and_monkey_is_not_a_uuid():
    from oapw.factories.base import _DOMAINS, _generate_for_field
    assert all(d.startswith("example.") for d in _DOMAINS)
    monkey = _generate_for_field("monkey", str, 1)
    assert not (isinstance(monkey, str) and len(monkey) == 32
                and all(c in "0123456789abcdef" for c in monkey))


def test_card_numbers_are_published_test_pans():
    from oapw.factories.common import _TEST_PANS, CreditCardFactory
    for _ in range(5):
        assert CreditCardFactory.build().number in _TEST_PANS.values()
