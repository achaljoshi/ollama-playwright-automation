"""Pilot safeguard for issue #3: OAPW_DISABLE_LLM_ASSERT_CACHE bypasses URL-keyed verdict caching."""

from __future__ import annotations

import pytest

from oapw.agents import executor as executor_mod
from oapw.agents.executor import Executor
from oapw.agents.models import AssertionResult, ExtractionResult


class FakePage:
    def __init__(self, text: str):
        self.url = "https://qa.example.com/cart"
        self.text = text

    async def evaluate(self, _script):
        return self.text


class FakeOllama:
    """Judges from the prompt's page text: '1 item' passes, anything else fails."""

    def prompt_hash(self, prompt: str, model: str, temperature: float) -> str:
        import hashlib

        return hashlib.blake2b(f"{model}:{temperature}:{prompt}".encode(), digest_size=16).hexdigest()

    async def generate_structured(self, prompt, schema, model, temperature):
        if schema is AssertionResult:
            passed = "Cart: 1 item" in prompt
            return AssertionResult(passed=passed, confidence=0.95,
                                   explanation="cart shows 1 item" if passed else "cart is empty")
        return ExtractionResult(value="1" if "Cart: 1 item" in prompt else "0", confidence=0.9)


class FakeCache:
    def __init__(self):
        self.store: dict = {}
        self.reads = 0
        self.writes = 0

    def get_llm(self, key):
        self.reads += 1
        return self.store.get(key)

    def set_llm(self, key, value):
        self.writes += 1
        self.store[key] = value


@pytest.fixture()
def executor(monkeypatch):
    async def fake_dom(page, max_elements=40):
        return ""

    monkeypatch.setattr(executor_mod, "_short_dom", fake_dom)
    ex = Executor.__new__(Executor)
    ex._ollama = FakeOllama()
    ex._model = "fake-model"
    ex._resolver = None
    ex._rag = None
    ex._cache = FakeCache()
    return ex


async def test_cache_false_greens_regressed_page_without_safeguard(executor, monkeypatch):
    monkeypatch.delenv("OAPW_DISABLE_LLM_ASSERT_CACHE", raising=False)
    page = FakePage("Cart: 1 item")
    assert (await executor._llm_assert("cart shows 1 item", page)).passed
    page.text = "Cart: empty"                       # the page regresses at the same URL
    assert (await executor._llm_assert("cart shows 1 item", page)).passed   # served from cache (issue #3)


async def test_safeguard_reevaluates_regressed_page(executor, monkeypatch):
    monkeypatch.setenv("OAPW_DISABLE_LLM_ASSERT_CACHE", "1")
    page = FakePage("Cart: 1 item")
    assert (await executor._llm_assert("cart shows 1 item", page)).passed
    page.text = "Cart: empty"
    result = await executor._llm_assert("cart shows 1 item", page)
    assert not result.passed                        # re-evaluated against the live page
    assert executor._cache.reads == 0 and executor._cache.writes == 0


async def test_safeguard_covers_extract(executor, monkeypatch):
    monkeypatch.setenv("OAPW_DISABLE_LLM_ASSERT_CACHE", "1")
    page = FakePage("Cart: 1 item")
    assert (await executor._llm_extract("how many items?", page)).value == "1"
    page.text = "Cart: empty"
    assert (await executor._llm_extract("how many items?", page)).value == "0"
    assert executor._cache.reads == 0 and executor._cache.writes == 0
