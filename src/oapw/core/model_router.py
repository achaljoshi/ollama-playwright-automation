"""Model router: every model call names its intent, and the intent picks the model.

Thinking work (planning a run, designing tests, judging evidence, reviewing) goes to the strongest
model the machine can hold; doing work (choosing the next browser action, finding an element, fixing a
step, drafting text) goes to a small fast one; writing code goes to a code model. A 7b model for every
call is slow, and a 3b model for judgments is wrong too often.

Three tiers, each a model name:
  strong   plan, design, review, evaluate, answer
  fast     act, draft
  code     code                        (falls back to strong, then fast)

Settings (System page, stored app-wide in $OAPW_HOME/settings.json):
  models        {"strong": "...", "fast": "...", "code": "..."}   empty = the defaults below
  intent_tiers  {"draft": "strong", ...}                          move an intent to another tier
  memory_saver  true: one chat model in memory at a time, unloaded soon after use and when the
                queue is empty (keeps an 8 GB machine usable while the team works)

Defaults: strong = the judge model (OAPW_OLLAMA_JUDGE_MODEL or qwen2.5:7b), fast =
OAPW_OLLAMA_DEFAULT_MODEL, code = the coder model (qwen2.5-coder:7b); agents.toml [team] can change
the judge and coder models too. ``recommended()`` suggests models for the machine's memory.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any

TIERS = ("strong", "fast", "code")


@dataclass(frozen=True)
class Intent:
    name: str
    tier: str
    num_ctx: int          # Ollama context window
    label: str
    effort: str = "medium"   # cloud models: how hard to think (low | medium | high)
    max_tokens: int = 16000  # cloud models: longest answer


INTENTS: dict[str, Intent] = {i.name: i for i in (
    Intent("plan", "strong", 8192, "Plan a test run; check a story is ready to test", "medium"),
    Intent("design", "strong", 8192, "Design test cases; turn a bug into a test case", "high", 64000),
    Intent("review", "strong", 8192, "Review a story before it is built", "high", 32000),
    Intent("evaluate", "strong", 6144, "Judge each check against its evidence; review verdicts; audit", "medium"),
    Intent("answer", "strong", 8192, "Answer questions on Ask the KB", "medium"),
    Intent("code", "code", 8192, "Write Playwright TypeScript tests", "high", 64000),
    Intent("act", "fast", 4096, "Pick the next browser action, find an element, fix a failed step", "low", 8000),
    Intent("draft", "fast", 4096, "Write bug drafts and short summaries", "low", 8000),
)}

# Which intent an agent's calls have when the call does not name one.
AGENT_INTENT: dict[str, str] = {
    "orchestrator": "plan", "test_designer": "design", "bug_retester": "design",
    "story_reviewer": "review", "reviewer": "evaluate", "auditor": "evaluate",
    "automation": "code", "bug_reporter": "draft", "curator": "draft", "server_logs": "draft",
    "exploratory": "act", "functional": "evaluate", "api": "evaluate", "regression": "evaluate",
    "cross_browser": "evaluate", "access": "evaluate", "data_access": "evaluate", "contract": "evaluate",
    "responsive": "evaluate", "accessibility": "evaluate", "performance": "evaluate", "visual": "evaluate",
    "security": "evaluate", "email_check": "evaluate", "localization": "evaluate", "load": "evaluate",
}

# Kept loaded for this long after a call. Short with the memory saver: an idle model is memory the
# browser and the person using the machine need.
KEEP_ALIVE = {"strong": "2m", "code": "2m", "fast": "3m"}
KEEP_ALIVE_RELAXED = "10m"


def _settings() -> dict[str, Any]:
    from oapw.project import home
    try:
        return json.loads((home() / "settings.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def memory_saver() -> bool:
    env = os.environ.get("OAPW_MEMORY_SAVER", "").strip().lower()
    if env:                                        # tests and scripts can switch it off
        return env not in ("0", "false", "no", "off")
    return bool(_settings().get("memory_saver", True))


def tier_models() -> dict[str, str]:
    """The model of each tier, from the provider the team uses (one provider for every agent)."""
    from oapw.llm import registry
    if not registry.is_local():
        models = registry.tier_models_for(registry.current())
        strong = models.get("strong") or models.get("fast") or ""
        return {"strong": strong, "fast": models.get("fast") or strong, "code": models.get("code") or strong}
    from oapw.core.config import get_config
    from oapw.team.config import team_config  # agents.toml [team] judge_model / coder_model, .env
    cfg, team = get_config(), team_config()
    chosen = _settings().get("models") or {}
    return {
        "strong": chosen.get("strong") or team.judge_model,
        "fast": chosen.get("fast") or cfg.ollama_default_model,
        "code": chosen.get("code") or team.coder_model,
    }


def tier_for(intent: str) -> str:
    over = (_settings().get("intent_tiers") or {}).get(intent)
    if over in TIERS:
        return over
    spec = INTENTS.get(intent)
    return spec.tier if spec else "fast"


def intent_for_agent(agent: str) -> str:
    return AGENT_INTENT.get(agent, "act")


# Agents that first step through the app (fast model) and judge at the end (strong model).
_STARTS_WITH_ACT = {"functional", "cross_browser", "regression", "exploratory"}


def first_tier(agent: str, pinned_model: str = "") -> str:
    """The tier an agent's first model call needs: the dispatcher runs work that starts on the model
    already in memory first, so the machine switches models less often."""
    if pinned_model:
        return next((t for t, m in tier_models().items() if m == pinned_model), "fast")
    return "fast" if agent in _STARTS_WITH_ACT else tier_for(intent_for_agent(agent))


def tier_of_model(model: str | None) -> str | None:
    if not model:
        return None
    return next((t for t, m in tier_models().items() if m in (model, model.removesuffix(":latest"))), None)


@dataclass(frozen=True)
class Route:
    intent: str
    tier: str
    model: str
    num_ctx: int
    keep_alive: str
    fallbacks: tuple[str, ...]        # tried in order when ``model`` is not pulled (Ollama only)
    provider: str = "ollama"
    effort: str = "medium"
    max_tokens: int = 16000


def route(intent: str) -> Route:
    from oapw.llm import registry
    tier = tier_for(intent)
    models = tier_models()
    provider = registry.current()
    spec = INTENTS.get(intent) or INTENTS["act"]
    if provider != "ollama":
        return Route(intent, tier, models[tier], spec.num_ctx, "", (), provider, spec.effort, spec.max_tokens)
    order = {"strong": ("strong", "fast"), "fast": ("fast", "strong"), "code": ("code", "strong", "fast")}[tier]
    chain = [models[t] for t in order]
    fallbacks = tuple(dict.fromkeys(m for m in chain[1:] if m != chain[0]))
    keep = KEEP_ALIVE[tier] if memory_saver() else KEEP_ALIVE_RELAXED
    return Route(intent, tier, chain[0], spec.num_ctx, keep, fallbacks, provider, spec.effort, spec.max_tokens)


def model_for(intent: str, available: set[str] | None = None) -> str:
    """The model for an intent; with ``available`` (pulled models) the first of its chain that exists."""
    r = route(intent)
    if not available:
        return r.model
    for m in (r.model, *r.fallbacks):
        if m in available or f"{m}:latest" in available:
            return m
    return r.model


# ── Machine ───────────────────────────────────────────────────────────────────

def memory_gb() -> float:
    try:
        if os.uname().sysname == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3).stdout
            return int(out.strip()) / 1024**3
        pages, size = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
        return pages * size / 1024**3
    except (OSError, ValueError):
        return 0.0


def recommended(gb: float | None = None) -> dict[str, str]:
    """Models that fit next to a browser in this much memory (Q4 sizes: 3b 1.9 GB, 7b 4.7, 14b 9, 32b 20)."""
    gb = memory_gb() if gb is None else gb
    if gb >= 48:
        return {"strong": "qwen2.5:32b", "fast": "qwen2.5:7b", "code": "qwen2.5-coder:32b"}
    if gb >= 24:
        return {"strong": "qwen2.5:14b", "fast": "qwen2.5:7b", "code": "qwen2.5-coder:14b"}
    if gb >= 14:
        return {"strong": "qwen2.5:14b", "fast": "qwen2.5:3b", "code": "qwen2.5-coder:7b"}
    return {"strong": "qwen2.5:7b", "fast": "qwen2.5:3b", "code": "qwen2.5-coder:7b"}


def overview() -> dict[str, Any]:
    """Everything the System page shows: tiers, intents, the machine and the advice for it."""
    from oapw.llm import registry
    models = tier_models()
    return {
        "provider": registry.current(), "local": registry.is_local(),
        "memory_gb": round(memory_gb(), 1), "recommended": recommended(), "models": models,
        "memory_saver": memory_saver(),
        "intents": [{"name": i.name, "label": i.label, "tier": tier_for(i.name), "default_tier": i.tier,
                     "model": models[tier_for(i.name)], "effort": i.effort} for i in INTENTS.values()],
    }
