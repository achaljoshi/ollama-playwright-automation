"""One model provider for the whole team (Claude, Bedrock, Foundry, Azure OpenAI, GitHub Models, Ollama),
cost and budgets, Voyage embeddings in two spaces, the knowledge-base rebuild, syntax-tree parsing,
Docling-style Markdown chunks and the test designer that searches the knowledge base itself.
No test calls a real service: every SDK client is a fake."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from typing import Any

import pytest
from fastapi.testclient import TestClient
from oapw.core import model_router
from oapw.enterprise import code_parser as cp
from oapw.enterprise import syntax
from oapw.knowledge import documents, embeddings, rebuild
from oapw.knowledge.vector_store import KnowledgeStore, fuse, sources_in, spaces_for
from oapw.llm import registry, usage
from oapw.llm.anthropic import AnthropicProvider
from oapw.llm.base import BudgetReached, CallOptions, Completion, Refused, Tool, Usage
from oapw.llm.openai_compat import OpenAICompatProvider
from oapw.llm.registry import CLOUD
from oapw.project import home
from oapw.team import board, dispatcher, ledger, llm, service
from oapw.team.agents.models import (
    ConditionList,
    CriterionJudgment,
    Readiness,
    ReviewJudgment,
    TestDesign,
)
from pydantic import BaseModel

from tests.unit.test_team_agents import (  # noqa: F401  (fixtures: fake app, project, home)
    acme,
    app_url,
)
from tests.unit.test_team_agents import home as _home  # noqa: F401


@pytest.fixture
def keyring_store(monkeypatch):
    import keyring
    store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, k: store.get((s, k)))
    monkeypatch.setattr(keyring, "set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, k: store.pop((s, k), None))
    return store


def _settings(**values: Any) -> None:
    path = home() / "settings.json"
    current = json.loads(path.read_text()) if path.exists() else {}
    current.update(values)
    path.write_text(json.dumps(current))
    registry.reset()


# ── Provider choice and routing ───────────────────────────────────────────────

def test_one_provider_fills_every_tier_and_a_bare_model_name_still_means_ollama(_home, monkeypatch):  # noqa: F811
    monkeypatch.delenv("OAPW_PROVIDER")
    assert registry.current() == "ollama" and model_router.route("design").provider == "ollama"
    _settings(provider="anthropic")
    r = model_router.route("design")
    assert (r.provider, r.model, r.effort, r.max_tokens) == ("anthropic", "claude-opus-5-5", "high", 64000)
    assert model_router.route("act").model == "claude-haiku-5-5" and model_router.route("act").effort == "low"
    _settings(providers={"anthropic": {"models": {"fast": "claude-sonnet-5-5"}}})
    assert model_router.tier_models() == {"strong": "claude-opus-5-5", "fast": "claude-sonnet-5-5",
                                          "code": "claude-opus-5-5"}
    _settings(provider="azure_openai")                     # deployments not named yet: no model
    assert model_router.route("design").model == ""
    with pytest.raises(ValueError):
        registry.clean("azure_openai", {"endpoint": "a\nb"})


def test_secrets_go_to_the_keyring_only_and_are_never_returned(_home, keyring_store, monkeypatch):  # noqa: F811
    from oapw.web.app import create_app
    app = create_app(port=7130, extra_hosts=("testserver",), start_scheduler=False, manage_system=False, auth=False)
    client = TestClient(app)
    client.headers["X-OAPW-Token"] = app.state.token
    r = client.post("/api/system/provider", json={"provider": "foundry", "name": "foundry",
                                                  "settings": {"resource": "my-res", "models": {"strong": "opus-dep"}}})
    assert r.status_code == 200, r.text
    r = client.post("/api/system/secret", json={"name": "foundry", "value": "sk-very-secret"})
    assert r.json()["saved"] is True and "sk-very" not in r.text
    r = client.post("/api/system/secret", json={"name": "voyage", "value": "pa-voyage-secret"})
    assert r.status_code == 200
    assert keyring_store == {("oapw:llm", "foundry"): "sk-very-secret", ("oapw:llm", "voyage"): "pa-voyage-secret"}
    settings_text = (home() / "settings.json").read_text()
    assert "secret" not in settings_text and json.loads(settings_text)["providers"]["foundry"]["resource"] == "my-res"
    monkeypatch.delenv("OAPW_PROVIDER")
    state = client.get("/api/system").text
    assert "sk-very" not in state and "pa-voyage" not in state
    assert '"has_secret":true' in state.replace(" ", "")
    assert client.post("/api/system/settings", json={"run_budget_usd": -1}).status_code == 400
    assert client.post("/api/system/provider", json={"provider": "nope"}).status_code == 400


# ── Cloud calls: parallel, recorded, budgeted ─────────────────────────────────

class _Out(BaseModel):
    answer: str = ""


class FakeCloud:
    name = "anthropic"
    label = "Fake Claude"
    capability = CLOUD

    def __init__(self) -> None:
        self.running = 0
        self.most = 0
        self.calls: list[CallOptions] = []

    async def complete(self, *, system, prompt, schema, opts):
        self.calls.append(opts)
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.02)
        self.running -= 1
        return Completion(text="hi", parsed=schema(answer="ok") if schema else None, model=opts.model,
                          usage=Usage(input=1000, output=500, cache_read=2000))

    async def tool_loop(self, **kw):
        return await self.complete(system=kw["system"], prompt=kw["prompt"], schema=kw["schema"], opts=kw["opts"])

    async def check(self, model):
        return "ok"


def test_cloud_calls_run_in_parallel_are_costed_and_stop_at_the_budget(_home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OAPW_PROVIDER", "anthropic")
    fake = FakeCloud()
    monkeypatch.setattr(registry, "get", lambda name=None: fake)
    team = llm.TeamLLM("test_designer", task_id="T9")

    async def go():
        return await asyncio.gather(*(team.structured("p", _Out, intent="design") for _ in range(3)))

    results = asyncio.run(go())
    assert [r.answer for r in results] == ["ok"] * 3 and fake.most == 3           # no local lock
    assert fake.calls[0].model == "claude-opus-5-5" and fake.calls[0].effort == "high"
    spent = usage.totals(task="T9")
    # Opus 5.5: 1000 in × $4 + 500 out × $20 + 2000 cache reads × $0.20, per million, three calls.
    assert spent["calls"] == 3 and spent["usd"] == pytest.approx(3 * (0.004 + 0.01 + 0.0004))
    assert any("model-call\tanthropic:claude-opus-5-5 design in=3000 out=500" in line or
               "anthropic:claude-opus-5-5 design in=3000 out=500" in line for line in ledger.tail(5))
    _settings(run_budget_usd=0.04)
    with pytest.raises(BudgetReached, match="this run's model budget"):
        asyncio.run(team.text("p"))
    assert len(fake.calls) == 3                                                   # the call was never sent


async def test_a_budget_stop_blocks_the_item_and_a_refusal_makes_it_unverified(acme, monkeypatch):  # noqa: F811
    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is Readiness:
            return Readiness(ready=True, focus="health", test_types=["api"])
        if self.agent == "test_designer":
            raise BudgetReached("monthly model budget reached ($100.00 of $100.00)")
        raise AssertionError(schema)

    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    task = service.create_task("health", "qa", ["api"])
    await dispatcher.dispatch_once()
    designer = next(i for i in board.list_items(task.id) if i.agent_type == "test_designer")
    assert designer.stage == "blocked" and "model budget: monthly model budget reached" in designer.reason
    assert designer.attempts <= 1

    async def refusing(self, prompt, schema, temperature=0.0, intent=""):
        if schema is Readiness:
            return Readiness(ready=True, focus="health", test_types=["api"])
        raise Refused("the model declined to answer (category: cyber)")

    monkeypatch.setattr(llm.TeamLLM, "structured", refusing)
    task = service.create_task("health again", "qa", ["api"])
    await dispatcher.dispatch_once()
    designer = next(i for i in board.list_items(task.id) if i.agent_type == "test_designer")
    assert designer.stage == "done" and designer.verdict == "unverified" and "declined" in designer.reason


# ── The Claude provider (fake SDK client) ─────────────────────────────────────

class _Stream:
    def __init__(self, msg):
        self.msg = msg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_final_message(self):
        return self.msg


class FakeAnthropic:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent: list[dict] = []
        self.beta = NS(messages=NS(stream=self._stream))

    def _stream(self, **params):
        self.sent.append({**params, "messages": list(params["messages"])})
        return _Stream(self.replies.pop(0))


def _msg(stop="end_turn", text="", parsed=None, content=None):
    return NS(stop_reason=stop, stop_details=NS(category="cyber") if stop == "refusal" else None,
              content=content if content is not None else [NS(type="text", text=text)], parsed_output=parsed,
              model="claude-opus-5-5", usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0,
                                                cache_creation_input_tokens=0))


async def test_claude_requests_use_structured_output_effort_caching_and_fallbacks():
    fake = FakeAnthropic([_msg(parsed=_Out(answer="yes")), _msg(stop="refusal")])
    p = AnthropicProvider("anthropic", "Claude", {}, "", client=fake)
    out = await p.complete(system="rule", prompt="q", schema=_Out,
                           opts=CallOptions(model="claude-opus-5-5", effort="high", max_tokens=64000))
    sent = fake.sent[0]
    assert out.parsed == _Out(answer="yes") and out.usage.input == 10
    assert sent["output_format"] is _Out and sent["output_config"] == {"effort": "high"}
    assert sent["cache_control"] == {"type": "ephemeral"} and sent["fallbacks"] == "default"
    assert sent["betas"] == ["server-side-fallback-2026-07-01"] and "temperature" not in sent
    with pytest.raises(Refused, match="cyber"):
        await p.complete(system="rule", prompt="q", schema=None, opts=CallOptions(model="claude-opus-5-5"))
    bedrock = AnthropicProvider("bedrock", "Bedrock", {}, "", client=FakeAnthropic([_msg(text="ok")]))
    await bedrock.complete(system="s", prompt="q", schema=None, opts=CallOptions(model="anthropic.claude-opus-5-5"))
    assert "fallbacks" not in bedrock._client.sent[0]                 # server-side fallbacks are not on Bedrock


async def test_claude_tool_loop_runs_tools_and_returns_the_structured_answer():
    use = NS(type="tool_use", id="tu1", name="kb_search", input={"query": "note limit"})
    fake = FakeAnthropic([_msg(stop="tool_use", content=[use]), _msg(parsed=_Out(answer="done"))])
    seen = []

    async def run(args):
        return f"found {args['query']}"

    p = AnthropicProvider("anthropic", "Claude", {}, "", client=fake)
    out = await p.tool_loop(system="s", prompt="q", tools=[Tool("kb_search", "d", {"type": "object"}, run)],
                            schema=_Out, opts=CallOptions(model="claude-opus-5-5"),
                            on_tool=lambda n, a, o: seen.append((n, o)))
    assert out.parsed.answer == "done" and seen == [("kb_search", "found note limit")]
    assert out.usage.input == 20 and out.tool_calls[0]["name"] == "kb_search"
    second = fake.sent[1]["messages"]
    assert second[-1]["content"][0] == {"type": "tool_result", "tool_use_id": "tu1", "content": "found note limit",
                                        "is_error": False}
    assert fake.sent[0]["tools"][0]["strict"] is True


async def test_openai_style_providers_fall_back_to_json_mode_when_a_strict_schema_is_refused():
    class Completions:
        def __init__(self):
            self.calls = []

        async def parse(self, **kw):
            self.calls.append(("parse", kw))
            raise TypeError("schema cannot be strict")

        async def create(self, **kw):
            self.calls.append(("create", kw))
            msg = NS(content='```json\n{"answer": "fine"}\n```', refusal=None, tool_calls=None)
            return NS(choices=[NS(message=msg, finish_reason="stop")],
                      usage=NS(prompt_tokens=7, completion_tokens=3, prompt_tokens_details=None))

    comps = Completions()
    p = OpenAICompatProvider("github_models", "GitHub Models", {"endpoint": "x"}, "t",
                             client=NS(chat=NS(completions=comps)))
    out = await p.complete(system="s", prompt="q", schema=_Out, opts=CallOptions(model="openai/gpt-4.1"))
    assert out.parsed.answer == "fine" and [c[0] for c in comps.calls] == ["parse", "create"]
    assert comps.calls[1][1]["response_format"] == {"type": "json_object"} and "temperature" in comps.calls[1][1]
    out = await p.complete(system="s", prompt="q", schema=None, opts=CallOptions(model="o4-mini", effort="low"))
    assert comps.calls[-1][1]["reasoning_effort"] == "low" and "temperature" not in comps.calls[-1][1]


# ── Voyage embeddings: two spaces, batches, the rebuild ───────────────────────

class FakeVoyage:
    """Vectors: [1, 0] for anything mentioning 'note', [0, 1] otherwise; code and text spaces differ."""

    def __init__(self):
        self.tokens = 0
        self.calls: list[tuple[str, int]] = []

    async def embed_documents(self, texts, space):
        self.calls.append((space, len(texts)))
        return [self._v(t, space) for t in texts]

    async def embed_query(self, text, space):
        return self._v(text, space)

    @staticmethod
    def _v(text, space):
        base = [1.0, 0.0] if "note" in text.lower() else [0.0, 1.0]
        return base + ([1.0] if space == "code" else [0.0])


def test_requests_stay_within_voyage_limits():
    texts = ["x" * 3000] * 250 + ["y"] * 1500
    groups = embeddings.batches(texts)
    assert sum(len(g) for g in groups) == len(texts)
    assert all(len(g) <= 1000 for g in groups)
    assert all(sum(len(texts[i]) // 3 for i in g) <= 100_000 for g in groups)



class _VoyageSDK:
    """A Voyage client with the reduced limits of an account without a payment method."""

    def __init__(self, limited=True):
        self.limited = limited
        self.requests: list[int] = []

    async def embed(self, texts, model, input_type, truncation):
        import voyageai.error as verr
        tokens = sum(len(t) // 4 + 1 for t in texts)
        if self.limited and tokens > 10_000:
            raise verr.RateLimitError("You have not yet added your payment method in the billing page and "
                                      "will have reduced rate limits of 3 RPM and 10K TPM.")
        self.requests.append(tokens)
        return NS(embeddings=[[0.1, 0.2] for _ in texts], total_tokens=tokens)


async def test_reduced_voyage_limits_slow_down_instead_of_failing():
    sdk, waits, now = _VoyageSDK(), [], [0.0]

    async def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    notices: list[str] = []
    voyage = embeddings.VoyageEmbeddings(client=sdk, sleep=sleep, clock=lambda: now[0])
    voyage.on_notice = notices.append
    texts = ["word " * 600] * 40                    # ~30k tokens: one request without the limit
    vectors = await voyage.embed_documents(texts, "text")
    assert len(vectors) == 40 and all(vectors)
    assert voyage.slow and len(notices) == 1 and "payment method" in notices[0]
    assert len(sdk.requests) > 3 and max(sdk.requests) <= 10_000     # split to fit the minute's tokens
    assert len(waits) >= len(sdk.requests) and min(waits) >= 20         # paced: under 3 a minute
    assert sum(sdk.requests) / (now[0] / 60) <= 10_000                   # and under 10K tokens a minute
    assert await voyage.embed_query("hello", "text")                      # searches work too, paced


async def test_unlimited_voyage_is_not_paced():
    sdk, waits = _VoyageSDK(limited=False), []

    async def sleep(seconds):
        waits.append(seconds)

    voyage = embeddings.VoyageEmbeddings(client=sdk, sleep=sleep)
    await voyage.embed_documents(["word " * 600] * 40, "text")
    assert len(sdk.requests) == 1 and not waits and not voyage.slow



async def test_code_scores_share_the_text_range(tmp_path):
    from oapw.knowledge.vector_store import score_scale

    class Fixed(FakeVoyage):
        async def embed_query(self, text, space):
            return [1.0, 0.0, 0.0]

        async def embed_documents(self, texts, space):
            return [[0.2, 0.98, 0.0] for _ in texts]         # cosine 0.2 to the query

    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=Fixed())
    await store.add_batch([{"id": "c", "text": "x", "metadata": {"source": "code"}},
                           {"id": "j", "text": "y", "metadata": {"source": "jira"}}])
    code = (await store.search("q", top_k=1, where={"source": "code"}))[0].score
    jira = (await store.search("q", top_k=1, where={"source": "jira"}))[0].score
    assert jira == pytest.approx(0.2, abs=0.01)
    assert code == pytest.approx(0.2 * score_scale("code"), abs=0.01) and code >= 0.3

async def test_unchanged_pieces_keep_their_vectors(tmp_path):
    fake = FakeVoyage()
    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=fake)
    doc = {"id": "code:web:a#x()", "text": "orders", "metadata": {"source": "code", "sha": "1"}}
    await store.add_batch([doc])
    await store.add_batch([{**doc, "metadata": {"source": "code", "sha": "2"}},
                           {"id": "code:web:b#y()", "text": "new", "metadata": {"source": "code"}}])
    assert fake.calls == [("code", 1), ("code", 1)]                 # only the new piece is embedded again
    got = store._part("code").get(ids=["code:web:a#x()"], include=["metadatas"])
    assert got["metadatas"][0]["sha"] == "2"
    await store.add_batch([{**doc, "text": "orders changed"}])
    assert fake.calls[-1] == ("code", 1)

async def test_code_and_text_live_in_separate_collections_and_open_searches_are_fused(tmp_path):
    fake = FakeVoyage()
    store = KnowledgeStore(data_dir=str(tmp_path / "kb"), voyage=fake)
    await store.add_batch([
        {"id": "code:web:a#__rules__", "text": "note max 4000", "metadata": {"source": "code", "repo_name": "web"}},
        {"id": "code:web:b#x()", "text": "orders", "metadata": {"source": "code", "repo_name": "web"}},
        {"id": "jira:ABC-1", "text": "Note too long bug", "metadata": {"source": "jira", "jira_key": "ABC-1"}},
    ])
    assert sorted(fake.calls) == [("code", 2), ("text", 1)]
    assert store._part("code").count() == 2 and store._part("text").count() == 1 and store.count() == 3
    code_hits = await store.search("note", top_k=1, where={"source": "code"})
    assert [h.id for h in code_hits] == ["code:web:a#__rules__"]
    both = await store.search("note", top_k=2)
    assert {h.id for h in both} == {"code:web:a#__rules__", "jira:ABC-1"}
    col = store._get_collection()
    assert col.get(where={"repo_name": "web"}, include=["metadatas"])["ids"] == ["code:web:a#__rules__", "code:web:b#x()"]
    assert col.get(ids=["jira:ABC-1"], include=["documents"])["documents"] == ["Note too long bug"]
    assert col.get(include=[], limit=2, offset=1)["ids"] == ["code:web:b#x()", "jira:ABC-1"]
    col.update(ids=["jira:ABC-1"], metadatas=[{"source": "jira", "jira_key": "ABC-1", "retired": "yes"}])
    assert store.fetch({"retired": "yes"})[0].id == "jira:ABC-1"
    col.delete(where={"repo_name": "web"})
    assert store.count() == 1


def test_filters_pick_the_right_spaces_and_fusion_ranks_by_position():
    assert sources_in({"$and": [{"source": "code"}, {"chunk_type": "rules"}]}) == {"code"}
    assert spaces_for({"source": {"$in": ["jira", "code"]}}) == ["code", "text"]
    assert spaces_for({"source": "jira"}) == ["text"] and spaces_for(None) == ["code", "text"]
    from oapw.knowledge.vector_store import SearchResult as R
    fused = fuse([[R("a", "", {}, 0.5), R("b", "", {}, 0.6)], [R("c", "", {}, 0.1), R("a", "", {}, 0.2)]], 3)
    assert [r.id for r in fused] == ["a", "c", "b"]


class _FakeOllamaEmbed:
    async def embed(self, text):
        return [1.0, 0.0, 0.0]

    async def embed_batch(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


async def test_the_rebuild_re_embeds_text_moves_to_voyage_and_reindexes_code(_home, tmp_path, monkeypatch, keyring_store):  # noqa: F811
    from oapw.knowledge import vector_store
    old = KnowledgeStore(data_dir=str(tmp_path / "chroma"), embedding_service=_FakeOllamaEmbed())
    await old.add_batch([
        {"id": "jira:ABC-1", "text": "Note too long", "metadata": {"source": "jira"}},
        {"id": "conf:1", "text": "Retention", "metadata": {"source": "confluence"}},
        {"id": "code:web:a#x()", "text": "old code", "metadata": {"source": "code"}},
    ])
    fake = FakeVoyage()
    monkeypatch.setattr(vector_store, "_store", KnowledgeStore(data_dir=str(tmp_path / "chroma")))
    monkeypatch.setattr(embeddings, "_voyage", fake)
    monkeypatch.delenv("OAPW_EMBEDDINGS")
    with pytest.raises(RuntimeError, match="Voyage AI key"):
        await rebuild.rebuild(print, lambda: False)
    keyring_store[("oapw:llm", "voyage")] = "pa-key"
    synced: list[list[str]] = []

    async def sync(ids, log):
        synced.append(ids)
        return {"added": 1}

    logs: list[str] = []
    result = await rebuild.rebuild(logs.append, lambda: False, ["c1"], sync)
    assert result["ok"] and result["copied"] == 2 and synced == [["c1"]]
    assert embeddings.backend() == "voyage"
    split = KnowledgeStore(data_dir=str(tmp_path / "chroma"), voyage=fake)
    assert split._part("text").count() == 2 and split._part("code").count() == 0   # code comes from the sync
    monkeypatch.setattr(vector_store, "_store", KnowledgeStore(data_dir=str(tmp_path / "chroma")))
    again = await rebuild.rebuild(logs.append, lambda: False, [], sync)
    assert again["copied"] == 0 and again["skipped"] == 2                         # resumes, never re-embeds
    monkeypatch.setattr(vector_store, "_store", KnowledgeStore(data_dir=str(tmp_path / "chroma")))
    assert rebuild.drop_legacy() and split.legacy_collection() is None


# ── Syntax trees and Markdown ─────────────────────────────────────────────────

CS = '''namespace Acme.Notes;
/// <summary>Notes API</summary>
[Authorize(Roles = "admin")]
public class NotesController : ControllerBase {
    /// Creates a note
    [HttpPost("notes")]
    public IActionResult Create(NoteDto dto) {
        if (dto.Text.Length > 4000) throw new ValidationException("Note is too long");
        return Ok();
    }
    public IActionResult Create(int id) { return Ok(); }
}
'''


def test_the_syntax_tree_finds_symbols_overloads_and_doc_comments():
    found = syntax.symbols(CS, "Api/NotesController.cs")
    assert [(s.kind, s.container, s.name) for s in found] == [
        ("class", "", "NotesController"), ("function", "NotesController", "Create"),
        ("function", "NotesController", "Create")]
    assert found[1].doc.startswith("/// Creates a note")
    chunks = cp.parse_file(CS, "api", "", "Api/NotesController.cs")
    ids = [c.id.split("#", 1)[1] for c in chunks]
    assert "NotesController.Create()" in ids and "NotesController.Create()#2" in ids
    cls = next(c for c in chunks if c.chunk_type == "class")
    assert "Members: Create(), Create()" in cls.text and cls.metadata["namespace"] == "Acme.Notes"
    rules = next(c for c in chunks if c.chunk_type == "rules")
    assert "Note is too long" in rules.text and "[Authorize(Roles" in rules.text
    tsx = "export const Editor = React.memo(({ v }: P) => <textarea value={v} />);\nexport const useNotes = () => [];\n"
    assert [(s.kind, s.name) for s in syntax.symbols(tsx, "src/Editor.tsx")] == [("component", "Editor"), ("hook", "useNotes")]


def test_markdown_is_chunked_by_section_with_its_path():
    md = "# Guide\n\nIntro.\n\n## Notes\n\nA note holds 4000 characters.\n\n### Limits\n\nNo more than 10 notes.\n"
    chunks = documents.chunk_markdown(md)
    assert chunks == ["Section: Guide\n\nIntro.", "Section: Guide > Notes\n\nA note holds 4000 characters.",
                      "Section: Guide > Notes > Limits\n\nNo more than 10 notes."]
    assert documents.looks_like_markdown(md) and not documents.looks_like_markdown("plain text")
    assert documents.docling_markdown("a.pdf", b"%PDF") is None                  # switched off in tests


# ── The test designer searches the knowledge base itself ──────────────────────

async def test_a_cloud_designer_searches_the_knowledge_base_and_cites_what_it_found(acme, monkeypatch):  # noqa: F811
    from oapw.knowledge.rag import KnowledgeSnippet
    from oapw.team.agents import base

    async def kb_snippets(self, query, top_k=None, source=None, where=None):
        if "limit" in query:
            return [KnowledgeSnippet(id="code:web:Notes.tsx#__rules__", text="L12: maxLength={4000}", source="code",
                                     title="rules", url="", score=0.9,
                                     metadata={"source": "code", "repo_name": "web", "file_path": "src/Notes.tsx",
                                               "chunk_type": "rules", "line_start": "12", "line_end": "12"})]
        return []

    monkeypatch.setattr(base.AgentContext, "kb_snippets", kb_snippets)
    monkeypatch.setattr(llm.TeamLLM, "capable", property(lambda self: True))
    monkeypatch.setattr(llm.TeamLLM, "context_chars", property(lambda self: 150_000))
    calls: list[str] = []

    async def tools(self, prompt, tools, schema, intent="", max_turns=12, on_tool=None, temperature=0.0):
        assert schema is ConditionList and "use the tools to fill the gaps" in prompt
        out = await tools[0].run({"query": "note length limit", "source": "code", "bugs_only": False})
        assert out.startswith("[CODE-1] Code: web/src/Notes.tsx (rules)")
        on_tool("kb_search", {"query": "note length limit", "source": "code", "bugs_only": False}, out)
        calls.append("tools")
        return Completion(parsed=ConditionList(conditions=[
            {"id": "1", "category": "boundary", "text": "A note of 4001 characters is rejected",
             "sources": ["CODE-1", "CODE-99"]}]))

    async def structured(self, prompt, schema, temperature=0.0, intent=""):
        if schema is Readiness:
            return Readiness(ready=True, focus="notes", test_types=["api"])
        if schema is TestDesign:
            assert "Design like a senior QA engineer" in prompt and "[CODE-1]" in prompt
            return TestDesign(cases=[{"title": "Too long", "type": "api", "conditions": ["1"],
                                      "api": {"method": "GET", "path": "/health"}}])
        if schema is ReviewJudgment:
            return ReviewJudgment(verdict="passed", confidence=0.9)
        return CriterionJudgment(verdict="passed", confidence=0.9, explanation="ok")

    monkeypatch.setattr(llm.TeamLLM, "tools", tools)
    monkeypatch.setattr(llm.TeamLLM, "structured", structured)
    task = service.create_task("ABC-7: note length", "qa", ["api"])
    await dispatcher.dispatch_once()
    designer = next(i for i in board.list_items(task.id) if i.agent_type == "test_designer")
    data = designer.result["data"]
    assert calls == ["tools"] and data["searches"][0]["input"]["query"] == "note length limit"
    assert [s["tag"] for s in data["conditions"][0]["sources"]] == ["CODE-1"]          # CODE-99 was invented
    assert any(s["tag"] == "CODE-1" and s["why"] == "designer search" for s in data["sources"])
    assert [s["tag"] for s in data["cases"][0]["sources"]] == ["CODE-1"]


# ── Budgets fail closed (issue #12) ──────────────────────────────────────────

def test_unpriced_cloud_model_is_refused_before_the_first_call(_home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OAPW_PROVIDER", "anthropic")
    _settings(providers={"anthropic": {"models": {"strong": "mystery-model-9000"}}})
    fake = FakeCloud()
    monkeypatch.setattr(registry, "get", lambda name=None: fake)
    team = llm.TeamLLM("test_designer", task_id="T-unpriced")
    with pytest.raises(BudgetReached, match="no price is known"):
        asyncio.run(team.structured("p", _Out, intent="design"))
    assert fake.calls == []                       # never sent: unknown cost cannot be budgeted
    _settings(prices={"mystery-model-9000": [1.0, 2.0]})
    assert asyncio.run(team.structured("p", _Out, intent="design")).answer == "ok"


def test_parallel_cloud_calls_stay_within_budget_plus_one_reservation(_home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OAPW_PROVIDER", "anthropic")
    _settings(prices={"claude-haiku-5-5": [10.0, 10.0]}, run_budget_usd=0.01)
    fake = FakeCloud()
    monkeypatch.setattr(registry, "get", lambda name=None: fake)
    team = llm.TeamLLM("functional", task_id="T-parallel")

    async def go():
        return await asyncio.gather(*(team.structured("p", _Out, intent="act") for _ in range(4)),
                                    return_exceptions=True)

    results = asyncio.run(go())
    refused = [r for r in results if isinstance(r, BudgetReached)]
    done = [r for r in results if not isinstance(r, BaseException)]
    assert done and refused                       # some ran, the burst was bounded
    spent = usage.totals(task="T-parallel")
    one_reservation = usage.estimate("claude-haiku-5-5", 1, 16000)
    assert spent["usd"] <= 0.01 + one_reservation
    assert spent["calls"] == len(done) == len(fake.calls)


def test_budget_settings_fail_closed(_home):  # noqa: F811
    _settings(run_budget_usd=0)                   # an explicit zero is honoured, not defaulted
    assert usage.budgets()["run"] == 0.0
    with pytest.raises(BudgetReached, match="budget is used up"):
        usage.check("T-zero")
    _settings(run_budget_usd="lots")
    with pytest.raises(BudgetReached, match="not a number"):
        usage.check("T-zero")
    (home() / "settings.json").write_text("{not json")
    with pytest.raises(BudgetReached, match="unreadable"):
        usage.check("T-zero")


def test_local_and_legacy_calls_are_recorded(_home):  # noqa: F811
    class FakeOllama:
        last_usage = (7, 3)
        suppress_record_hook = False

        async def list_models(self):
            return ["qwen-test"]

        async def generate_structured(self, *, prompt, schema, model=None, system=None, temperature=0.0,
                                      keep_alive=None, num_ctx=None):
            return schema(answer="ok")

        async def generate(self, **kw):
            return "ok"

    team = llm.TeamLLM("functional", ollama=FakeOllama(), task_id="T-local")
    assert asyncio.run(team.structured("p", _Out, intent="act")).answer == "ok"
    spent = usage.totals(task="T-local")
    assert spent["calls"] == 1 and spent["input"] == 7 and spent["output"] == 3 and spent["usd"] == 0.0

    token = usage.set_task_context("T-legacy")
    try:
        llm._legacy_model_call("qwen-test", 11, 5)
    finally:
        usage.reset_task_context(token)
    spent = usage.totals(task="T-legacy")
    assert spent["calls"] == 1 and spent["input"] == 11
    assert any("legacy-stepping" in line and "model-call" in line for line in ledger.tail(10))


def test_cloud_provider_with_ollama_stopped_blocks_stepping_up_front(_home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OAPW_PROVIDER", "anthropic")

    class Stopped:
        async def list_models(self):
            raise RuntimeError("connection refused")

    monkeypatch.setattr("oapw.core.ollama_client.get_ollama_client", lambda: Stopped())
    ready, why = asyncio.run(llm.legacy_stepping_ready())
    assert not ready and "step agent" in why and "Ollama is not reachable" in why


