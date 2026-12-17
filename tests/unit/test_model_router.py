"""Model router: intents pick models, settings move them, and the memory saver keeps one model loaded."""

from __future__ import annotations

import json

import httpx
import pytest
from oapw.core import model_router as mr
from oapw.core import ollama_client as oc


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    monkeypatch.setenv("OAPW_OLLAMA_DEFAULT_MODEL", "qwen2.5:3b")
    monkeypatch.delenv("OAPW_OLLAMA_JUDGE_MODEL", raising=False)
    monkeypatch.delenv("OAPW_MEMORY_SAVER", raising=False)       # these tests check the saver itself
    oc._LAST_MODEL = None
    yield tmp_path
    oc._LAST_MODEL = None


def _settings(home, **values):
    (home / "settings.json").write_text(json.dumps(values))


def test_intents_pick_their_tier_and_model():
    assert mr.route("design").model == "qwen2.5:7b" and mr.route("design").tier == "strong"
    assert mr.route("evaluate").model == "qwen2.5:7b"
    assert mr.route("act").model == "qwen2.5:3b" and mr.route("act").num_ctx < mr.route("design").num_ctx
    assert mr.route("draft").tier == "fast"
    assert mr.route("code").model == "qwen2.5-coder:7b" and mr.route("code").fallbacks == ("qwen2.5:7b", "qwen2.5:3b")
    assert mr.intent_for_agent("test_designer") == "design" and mr.intent_for_agent("functional") == "evaluate"
    assert mr.intent_for_agent("something-new") == "act"


def test_settings_move_models_and_intents(home):
    _settings(home, models={"strong": "qwen2.5:14b"}, intent_tiers={"draft": "strong"}, memory_saver=False)
    assert mr.route("design").model == "qwen2.5:14b" and mr.route("draft").model == "qwen2.5:14b"
    assert mr.route("act").model == "qwen2.5:3b"
    assert mr.route("act").keep_alive == mr.KEEP_ALIVE_RELAXED and not mr.memory_saver()


def test_missing_models_fall_back_along_the_tier_chain():
    assert mr.model_for("design", {"qwen2.5:3b"}) == "qwen2.5:3b"
    assert mr.model_for("act", {"qwen2.5:7b"}) == "qwen2.5:7b"
    assert mr.model_for("code", {"qwen2.5:7b", "qwen2.5:3b"}) == "qwen2.5:7b"


def test_recommendations_follow_memory():
    assert mr.recommended(8)["strong"] == "qwen2.5:7b" and mr.recommended(8)["fast"] == "qwen2.5:3b"
    assert mr.recommended(16)["strong"] == "qwen2.5:14b"
    assert mr.recommended(64)["strong"] == "qwen2.5:32b"


def test_work_that_starts_on_the_loaded_model_goes_first():
    assert mr.first_tier("functional") == "fast" and mr.first_tier("reviewer") == "strong"
    assert mr.first_tier("x", pinned_model="qwen2.5:7b") == "strong"
    assert mr.tier_of_model("qwen2.5:7b") == "strong" and mr.tier_of_model(None) is None


def test_settings_are_validated(home):
    from oapw.web import system
    with pytest.raises(ValueError):
        system.save_settings(models={"huge": "x"})
    with pytest.raises(ValueError):
        system.save_settings(intent_tiers={"design": "tiny"})
    saved = system.save_settings(models={"strong": " qwen2.5:14b "}, intent_tiers={"design": "strong", "draft": "strong"},
                                 memory_saver=0)
    assert saved["models"] == {"strong": "qwen2.5:14b"}
    assert saved["intent_tiers"] == {"draft": "strong"}           # defaults are not stored
    assert saved["memory_saver"] is False
    names = [m["name"] for m in system.required_models()]
    assert names[:2] == ["qwen2.5:3b", "qwen2.5:14b"] and len(names) == len(set(names))


async def test_team_llm_routes_each_call_by_intent():
    from oapw.team import llm as team_llm
    from oapw.team.agents.models import CriterionJudgment

    seen = []

    class Ollama:
        async def list_models(self):
            return ["qwen2.5:7b", "qwen2.5:3b"]

        async def generate_structured(self, prompt, schema, model, system, temperature, keep_alive, num_ctx):
            seen.append((model, num_ctx, keep_alive))
            return CriterionJudgment(verdict="passed", confidence=1, explanation="")
    team_llm.reset()
    llm = team_llm.TeamLLM("functional", ollama=Ollama())
    await llm.structured("judge this", CriterionJudgment)                       # agent default: evaluate
    await llm.structured("fix the step", CriterionJudgment, intent="act")
    assert [s[0] for s in seen] == ["qwen2.5:7b", "qwen2.5:3b"] and seen[1][1] == 4096
    pinned = team_llm.TeamLLM("functional", "llama3.2:1b", ollama=Ollama())     # agents.toml pin wins
    await pinned.structured("x", CriterionJudgment, intent="design")
    assert seen[-1][0] == "llama3.2:1b"


def _ollama(handler):
    real = httpx.AsyncClient
    return lambda **kw: real(transport=httpx.MockTransport(handler), **kw)


async def test_memory_saver_unloads_the_other_model_before_switching(home, monkeypatch):
    loaded = {"qwen2.5:7b", "nomic-embed-text:latest"}
    calls = []

    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in sorted(loaded)]})
        body = json.loads(request.content)
        if body.get("keep_alive") == 0:
            calls.append(("unload", body["model"]))
            loaded.discard(body["model"])
            return httpx.Response(200, json={})
        calls.append(("generate", body["model"], body.get("keep_alive")))
        loaded.add(body["model"])
        return httpx.Response(200, content=b'{"response":"ok","done":true}\n')

    monkeypatch.setattr(oc.httpx, "AsyncClient", _ollama(handler))
    client = oc.OllamaClient(base_url="http://ollama.test", timeout=5)
    await client.generate("step", model="qwen2.5:3b")
    assert calls[0] == ("unload", "qwen2.5:7b") and calls[1][:2] == ("generate", "qwen2.5:3b")
    assert "nomic-embed-text:latest" in loaded                                  # embeddings stay
    assert calls[1][2] == mr.route("act").keep_alive                            # short keep-alive by default
    calls.clear()
    await client.generate("again", model="qwen2.5:3b")                          # same model: no lookups
    assert [c[0] for c in calls] == ["generate"]

    _settings(home, memory_saver=False)
    calls.clear()
    await client.generate("judge", model="qwen2.5:7b")
    assert [c[0] for c in calls] == ["generate"] and {"qwen2.5:3b", "qwen2.5:7b"} <= loaded


async def test_dispatcher_frees_models_when_the_queue_is_empty(home, monkeypatch):
    from oapw.team import dispatcher
    gone = []

    class Client:
        async def unload_chat_models(self, keep=""):
            gone.append("all")
            return ["qwen2.5:7b"]
    monkeypatch.setattr(oc, "get_ollama_client", lambda: Client())
    oc._LAST_MODEL = "qwen2.5:7b"
    await dispatcher._free_models()
    assert gone == ["all"] and oc._LAST_MODEL is None
    _settings(home, memory_saver=False)
    await dispatcher._free_models()
    assert gone == ["all"]
