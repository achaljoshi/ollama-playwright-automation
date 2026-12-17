"""Per-agent settings: budget, attempts, write capability, and an optional fixed model.

Models are chosen per call by the model router (oapw.core.model_router) from the call's intent:
the strong model plans, designs and judges, the fast one acts and drafts, the code model writes code.
``model`` here pins one agent to one model and is meant for experiments only.

Override any value in ``.oapw/team/agents.toml``::

    [team]
    max_parallel = 1

    [agents.functional]
    budget_s = 1200
    model = "qwen2.5:3b"
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from typing import Any

from oapw.core.config import get_config
from oapw.team.store import team_dir

JUDGE = "judge"      # placeholder: resolved to OAPW_OLLAMA_JUDGE_MODEL or qwen2.5:7b
DEFAULT = "default"  # placeholder: resolved to OAPW_OLLAMA_DEFAULT_MODEL
CODER = "coder"      # placeholder: a code model (qwen2.5-coder:7b); falls back to the judge, then the default


@dataclass(frozen=True)
class AgentConfig:
    model: str = DEFAULT
    writes: bool = False            # may send POST/PUT/PATCH/DELETE (subject to env policy)
    budget_s: int = 900             # wall-clock budget per attempt
    max_attempts: int = 2           # attempts before the item is failed/blocked
    allow_write_paths: tuple[str, ...] = ()
    kb_top_k: int = 4               # bounded retrieval: small models have small context


_DEFAULTS: dict[str, AgentConfig] = {
    "orchestrator":  AgentConfig(budget_s=600),
    "test_designer": AgentConfig(budget_s=1800, kb_top_k=6),   # two model calls (conditions, cases)
    "smoke":         AgentConfig(budget_s=300, max_attempts=2),
    "functional":    AgentConfig(writes=True, budget_s=900),
    "api":           AgentConfig(writes=True, budget_s=900),
    "regression":    AgentConfig(writes=True, budget_s=1800),
    "exploratory":   AgentConfig(budget_s=1200),
    "accessibility": AgentConfig(budget_s=600),
    "performance":   AgentConfig(budget_s=600),
    "visual":        AgentConfig(budget_s=600),
    "security":      AgentConfig(budget_s=900),
    "cross_browser": AgentConfig(writes=True, budget_s=1800),
    "access":        AgentConfig(budget_s=1500),
    "test_data":     AgentConfig(writes=True, budget_s=600),
    "data_access":   AgentConfig(budget_s=1500),
    "contract":      AgentConfig(budget_s=900),
    "responsive":    AgentConfig(budget_s=900),
    "reviewer":      AgentConfig(budget_s=600, max_attempts=1),
    "bug_reporter":  AgentConfig(budget_s=300),
    "curator":       AgentConfig(budget_s=600),
    "auditor":       AgentConfig(budget_s=600, max_attempts=1),
    "automation":    AgentConfig(budget_s=1800, max_attempts=1),
    "story_reviewer": AgentConfig(budget_s=600, max_attempts=1),
    "bug_retester":  AgentConfig(budget_s=600),
    "server_logs":   AgentConfig(budget_s=180),
    "coverage":      AgentConfig(budget_s=900, max_attempts=1),
    "email_check":   AgentConfig(budget_s=300),
    "localization":  AgentConfig(budget_s=900),
    "tms_sync":      AgentConfig(budget_s=300, max_attempts=1),
    "load":          AgentConfig(budget_s=600, max_attempts=1),
}


@dataclass(frozen=True)
class TeamConfig:
    max_parallel: int = 1           # work items at once; 1 suits 8 GB (browser + model)
    judge_model: str = "qwen2.5:7b"
    coder_model: str = "qwen2.5-coder:7b"
    keep_alive: str = "5m"          # how long Ollama keeps the current model loaded


def _overrides() -> dict[str, Any]:
    path = team_dir() / "agents.toml"
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def team_config() -> TeamConfig:
    cfg = get_config()
    base = TeamConfig(judge_model=cfg.ollama_judge_model or "qwen2.5:7b")
    over = _overrides().get("team", {})
    return replace(base, **{k: v for k, v in over.items() if k in TeamConfig.__dataclass_fields__})


def agent_config(name: str) -> AgentConfig:
    base = _DEFAULTS.get(name, AgentConfig())
    over = _overrides().get("agents", {}).get(name, {})
    fields: dict[str, Any] = {k: (tuple(v) if k == "allow_write_paths" else v)
              for k, v in over.items() if k in AgentConfig.__dataclass_fields__}
    return replace(base, **fields)


def resolve_model(model: str) -> str:
    from oapw.core import model_router
    tiers = model_router.tier_models()
    if model == JUDGE:
        return tiers["strong"]
    if model == CODER:
        return tiers["code"]
    if model == DEFAULT:
        return tiers["fast"]
    return model


def agent_model(name: str) -> str:
    """The model an agent's own calls use: its pinned model, else the router's choice for its intent."""
    from oapw.core import model_router
    pinned = agent_config(name).model
    if pinned and pinned != DEFAULT:
        return resolve_model(pinned)
    return model_router.route(model_router.intent_for_agent(name)).model
