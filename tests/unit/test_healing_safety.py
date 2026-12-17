"""Issue #4 (P1+P2): healing must never silently act on the wrong element."""

from __future__ import annotations

import pytest
from oapw.agents.locator_resolver import (
    LocatorResolver,
    _candidate_from_fingerprint,
    _try_locator,
)
from oapw.healing.fingerprint import (
    ElementFingerprint,
    find_best_match,
    is_destructive_intent,
)
from oapw.healing.strategies import HealAttempt, _try


def _button(text: str) -> dict:
    return {"role": "button", "text": text, "tag": "button"}


class TestFindBestMatchSafety:
    def test_renamed_delete_picks_remove_account_never_decoy(self):
        """Acceptance: 'Delete account' renamed to 'Remove account' plus a
        'Delete item' decoy -> picks Remove account (or fails), never the decoy."""
        target = ElementFingerprint(
            role="button", name="Delete account", text="Delete account"
        )
        candidates = [_button("Delete item"), _button("Remove account")]
        result = find_best_match(target, candidates, threshold=0.85)
        assert result is not None
        el, score = result
        assert el["text"] == "Remove account"
        assert score >= 0.85

    def test_ambiguous_page_fails_heal(self):
        """Two equally-good candidates -> no margin -> heal fails."""
        target = ElementFingerprint(role="button", name="Save", text="Save")
        candidates = [_button("Save"), _button("Save")]
        assert find_best_match(target, candidates) is None

    def test_below_minimum_score_fails(self):
        target = ElementFingerprint(role="button", name="Delete account", text="Delete account")
        # Only the decoy exists: shares the verb but not the object.
        assert find_best_match(target, [_button("Delete item")], threshold=0.85) is None

    def test_clear_winner_accepted(self):
        target = ElementFingerprint(role="button", name="Sign in", text="Sign in")
        candidates = [_button("Login"), _button("Cancel")]
        result = find_best_match(target, candidates)
        assert result is not None
        assert result[0]["text"] == "Login"

    def test_destructive_intent_detection(self):
        assert is_destructive_intent("click the Delete account button")
        assert is_destructive_intent("Pay now")
        assert not is_destructive_intent("open the settings page")


class FakeLocator:
    """Minimal Playwright Locator stand-in."""

    def __init__(self, count=1, visible=True, enabled=True, editable=True):
        self._count = count
        self._visible = visible
        self._enabled = enabled
        self._editable = editable

    @property
    def first(self):
        return self

    async def count(self):
        return self._count

    async def is_visible(self):
        return self._visible

    async def is_enabled(self):
        return self._enabled

    async def is_editable(self):
        return self._editable


class TestStrictVerification:
    async def test_two_matches_fail_instead_of_first(self):
        """Acceptance: a locator matching 2 visible elements fails."""
        assert await _try_locator(FakeLocator(count=2)) is None
        assert await _try(FakeLocator(count=2)) is None

    async def test_single_visible_enabled_match_passes(self):
        loc = FakeLocator(count=1)
        assert await _try_locator(loc) is loc
        assert await _try(loc) is loc

    async def test_disabled_element_fails(self):
        assert await _try_locator(FakeLocator(enabled=False)) is None
        assert await _try(FakeLocator(enabled=False)) is None

    async def test_hidden_element_fails(self):
        assert await _try(FakeLocator(visible=False)) is None

    async def test_non_editable_field_fails_when_editable_required(self):
        assert await _try(FakeLocator(editable=False), require_editable=True) is None
        assert await _try(FakeLocator(editable=True), require_editable=True) is not None


class TestCandidateFromFingerprint:
    def test_role_and_name_from_fresh_fingerprint(self):
        fp = ElementFingerprint(role="button", name="Remove account", text="Remove account")
        candidate = _candidate_from_fingerprint(fp, confidence=0.94)
        assert candidate is not None
        assert candidate.role == "button"
        assert candidate.name == "Remove account"
        assert candidate.confidence == 0.94

    def test_testid_preferred(self):
        fp = ElementFingerprint(role="button", name="Go", testid="go-btn")
        candidate = _candidate_from_fingerprint(fp, confidence=0.8)
        assert candidate is not None
        assert candidate.value == "go-btn"

    def test_empty_fingerprint_yields_no_candidate(self):
        assert _candidate_from_fingerprint(ElementFingerprint(), 0.9) is None


# ── Resolver heal-cache behaviour (P2) ────────────────────────────────────────


class FakePage:
    """Page whose buttons can be renamed between resolves."""

    def __init__(self, buttons: list[str]):
        self.url = "https://qa.example.com/account"
        self.buttons = buttons

    def get_by_role(self, role, name=None):
        matches = [b for b in self.buttons if name is None or b == name]
        return FakeLocator(count=len(matches))

    def get_by_text(self, text, exact=True):
        return FakeLocator(count=sum(1 for b in self.buttons if b == text))

    def get_by_label(self, text):
        return FakeLocator(count=0)

    def get_by_placeholder(self, text):
        return FakeLocator(count=0)

    def get_by_test_id(self, text):
        return FakeLocator(count=0)

    async def content(self):
        return "<html><body>" + "".join(
            f"<button>{b}</button>" for b in self.buttons
        ) + "</body></html>"


class FakeCache:
    def __init__(self):
        self.locators: dict = {}
        self.llm: dict = {}

    def get_locator(self, key):
        return self.locators.get(key)

    def set_locator(self, key, value):
        self.locators[key] = value

    def get_llm(self, key):
        return self.llm.get(key)

    def set_llm(self, key, value):
        self.llm[key] = value


class FakeHealer:
    """Heals 'Delete account' to the renamed 'Remove account' button."""

    def __init__(self):
        self.calls = 0

    async def heal_with_details(self, intent, original_locator, target_fp, page):
        self.calls += 1
        return HealAttempt(
            strategy="fingerprint",
            locator=page.get_by_role("button", name="Remove account"),
            confidence=0.94,
            reasoning="Fingerprint match (score=0.94)",
        )


@pytest.fixture()
def resolver(monkeypatch):
    async def fake_fp(self, locator):
        # The healed element is the renamed button.
        return ElementFingerprint(
            role="button", name="Remove account", text="Remove account"
        )

    monkeypatch.setattr(LocatorResolver, "_extract_fp", fake_fp)
    r = LocatorResolver.__new__(LocatorResolver)
    r._ollama = None
    r._model = "fake"
    r._cache = FakeCache()
    r._healer = FakeHealer()
    r.last_resolution = {}
    return r


async def test_healed_locator_cached_from_fresh_fingerprint(resolver):
    """Acceptance (P2): after healing a renamed button, the cached entry
    resolves to the renamed button; second resolve is a clean hit with no
    further heal event."""
    page = FakePage(["Remove account", "Delete item"])
    # Seed a stale cache entry pointing at the old label.
    from oapw.core.browser import get_page_signature

    sig = await get_page_signature(page)
    resolver._cache.set_locator(
        f"Delete account button|{sig}",
        {
            "locator_str": "Delete account",
            "strategy": "role",
            "value": "Delete account",
            "role": "button",
            "name": "Delete account",
            "confidence": 1.0,
            "fingerprint": ElementFingerprint(
                role="button", name="Delete account", text="Delete account"
            ).to_dict(),
        },
    )

    healed = await resolver.resolve("Delete account button", page)
    assert healed is not None
    assert resolver._healer.calls == 1
    assert resolver.last_resolution["healed"] is True
    assert resolver.last_resolution["confidence"] == 0.94

    entry = resolver._cache.get_locator(f"Delete account button|{sig}")
    assert entry["name"] == "Remove account"        # fresh, not stale-fabricated
    assert entry["confidence"] == 0.94              # real confidence, not 0.9
    assert entry["fingerprint"]["name"] == "Remove account"

    # Second resolve: clean cache hit, no new heal.
    again = await resolver.resolve("Delete account button", page)
    assert again is not None
    assert resolver._healer.calls == 1
    assert resolver.last_resolution["healed"] is False


async def test_role_only_candidate_never_resolves(resolver):
    from oapw.agents.models import LocatorCandidate, LocatorStrategy

    page = FakePage(["Cancel"])
    candidate = LocatorCandidate(
        strategy=LocatorStrategy.ROLE, role="button", value="", confidence=0.5
    )
    assert resolver._candidate_to_locator(candidate, page) is None
