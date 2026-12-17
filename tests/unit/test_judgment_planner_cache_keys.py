"""Issue #3: judgment/planner cache keys must cover the inputs their outputs depend on."""

from __future__ import annotations

from oapw.agents import planner as planner_mod
from oapw.agents.models import Plan
from oapw.agents.planner import Planner, _PlannerResponse
from oapw.qa_agent.judgment import JudgmentEngine, _JudgmentResponse
from oapw.qa_agent.models import JudgmentClassification, SuggestedAction


class FakeCache:
    def __init__(self):
        self.llm: dict = {}
        self.plans: dict = {}

    def get_llm(self, key):
        return self.llm.get(key)

    def set_llm(self, key, value):
        self.llm[key] = value

    def get_plan(self, key):
        return self.plans.get(key)

    def set_plan(self, key, value):
        self.plans[key] = value


class FakeOllama:
    def __init__(self):
        self.calls = 0

    def prompt_hash(self, prompt: str, model: str, temperature: float) -> str:
        import hashlib

        return hashlib.blake2b(
            f"{model}:{temperature}:{prompt}".encode(), digest_size=16
        ).hexdigest()

    async def generate_structured(self, prompt, schema, model=None, temperature=0.0, system=None, **kw):
        self.calls += 1
        if schema is _JudgmentResponse:
            # Classification flips with the expected behaviour in the prompt.
            real = "EXPECTED-MODAL" in prompt
            return _JudgmentResponse(
                classification=(
                    JudgmentClassification.REAL_BUG if real else JudgmentClassification.UNCLEAR
                ),
                confidence=0.9,
                hypothesis="h",
                evidence=[],
                suggested_action=SuggestedAction.INVESTIGATE,
            )
        return _PlannerResponse(steps=[])


def _judgment_engine():
    engine = JudgmentEngine.__new__(JudgmentEngine)
    engine._ollama = FakeOllama()
    engine._model = "fake-model"
    engine._use_kb = False
    engine._kb = None
    engine._cache = FakeCache()
    return engine


async def test_judgment_reevaluates_when_expectation_changes():
    engine = _judgment_engine()
    first = await engine.judge(
        "test_modal", "EXPECTED-MODAL modal should appear", "AssertionError: no modal"
    )
    assert first.classification == JudgmentClassification.REAL_BUG
    # Same test + same error, different expectation: must not serve the cached verdict.
    second = await engine.judge(
        "test_modal", "page stays put", "AssertionError: no modal"
    )
    assert second.classification == JudgmentClassification.UNCLEAR
    assert engine._ollama.calls == 2


async def test_judgment_hits_cache_for_identical_inputs():
    engine = _judgment_engine()
    await engine.judge("test_modal", "EXPECTED-MODAL modal should appear", "AssertionError: no modal")
    await engine.judge("test_modal", "EXPECTED-MODAL modal should appear", "AssertionError: no modal")
    assert engine._ollama.calls == 1


class FakePage:
    def __init__(self, dom: str):
        self.url = "https://qa.example.com/cart"
        self.dom = dom


def _planner(monkeypatch):
    async def fake_dom(page, max_elements=40):
        return page.dom

    monkeypatch.setattr(planner_mod, "get_dom_context", fake_dom)
    planner = Planner.__new__(Planner)
    planner._ollama = FakeOllama()
    planner._model = "fake-model"
    planner._rag = None
    planner._cache = FakeCache()
    return planner


async def test_planner_reevaluates_when_dom_changes(monkeypatch):
    planner = _planner(monkeypatch)
    page = FakePage("button: Checkout")
    assert isinstance(await planner.plan("buy the item", page), Plan)
    page.dom = "button: Checkout disabled"          # same URL, changed content
    await planner.plan("buy the item", page)
    assert planner._ollama.calls == 2


async def test_planner_hits_cache_for_unchanged_dom(monkeypatch):
    planner = _planner(monkeypatch)
    page = FakePage("button: Checkout")
    await planner.plan("buy the item", page)
    await planner.plan("buy the item", page)
    assert planner._ollama.calls == 1
