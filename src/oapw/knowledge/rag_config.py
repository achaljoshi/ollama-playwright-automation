"""Every knowledge-base retrieval setting in one place, with its default and what it does.

Values come from, in order: these defaults, the ``"rag"`` section of ``~/.oapw/settings.json``, and
environment variables ``OAPW_RAG_<NAME>`` (for one-off runs and evaluation experiments, e.g.
``OAPW_RAG_RERANK=0``). ``qa-team kb eval --set name=value`` sets the same values for one run.

Each improvement can be switched off on its own. Defaults are the measured best configuration; see
docs/rag-audit.md for the evaluation behind each one. Not on by default: ``multi_query`` (measured: no
gain, six times slower). ``strict_grounding`` is on by the owner's choice.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields, replace
from typing import Any


@dataclass(frozen=True)
class RagConfig:
    # ── Ingestion (Jira, Confluence) ──────────────────────────────────────────
    chunk_tickets: bool = True        # split tickets and pages by section instead of one truncated entry
    chunk_tokens: int = 300           # target chunk size (about 4 characters a token)
    chunk_overlap: float = 0.12       # share of a chunk repeated at the start of the next
    redact_secrets: bool = True       # remove passwords, tokens and keys from text before it is stored
    # ── Retrieval ─────────────────────────────────────────────────────────────
    min_score: float = 0.3            # agents and the test designer: weaker matches are dropped
    ask_min_score: float = 0.2        # Ask the KB
    candidates: int = 3               # candidates fetched = top_k × this, before filtering
    code_scale: float = 2.0           # code similarities scaled to the text range (voyage-code-4 runs low)
    hybrid: bool = True               # add keyword (BM25) search to similarity search
    keyword_candidates: int = 30      # keyword hits considered a search
    keyword_score: float = 0.5        # a keyword hit's score when it has all the question's rare words
    rerank: bool = True               # rerank candidates with Voyage's reranker
    rerank_model: str = "rerank-2.5"
    rerank_candidates: int = 30       # how many candidates the reranker reads
    rerank_min_score: float = 0.3     # reranker relevance below this is dropped (agents: breadth matters)
    rerank_answer_min_score: float = 0.5  # Ask the KB: below this the answer is "I don't know"
    one_per_parent: bool = True       # keep only the best chunk of each ticket or page
    expand_parent: bool = True        # give the model the matched chunk with its neighbours
    multi_query: bool = False         # rewrite the question three ways with the fast model (extra calls)
    # ── Context and answers ───────────────────────────────────────────────────
    edge_order: bool = True           # strongest sources first and last in the prompt
    strict_grounding: bool = True     # Ask the KB: cite every claim, fixed "I don't know" when unsupported
    answer_temperature: float = 0.1
    log_queries: bool = True          # Ask the KB: log question, retrieved IDs, scores and answer
    # ── Experiments ───────────────────────────────────────────────────────────
    text_collection: str = ""         # use another text collection (evaluation experiments only)


_BOOL = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False, "no": False, "off": False}
_overrides: dict[str, Any] = {}


def _coerce(name: str, value: Any) -> Any:
    kind = {f.name: f.type for f in fields(RagConfig)}[name]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text not in _BOOL:
            raise ValueError(f"rag.{name} must be true or false")
        return _BOOL[text]
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    return str(value)


def get() -> RagConfig:
    names = {f.name for f in fields(RagConfig)}
    values: dict[str, Any] = {}
    # Issue #22: one bad value must neither raise on every search nor
    # discard the whole section — coerce per key, warn, and skip the bad one.
    import logging
    log = logging.getLogger("oapw.rag_config")
    try:
        from oapw.project import home
        saved = json.loads((home() / "settings.json").read_text()).get("rag") or {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, AttributeError):
        saved = {}
    for k, v in saved.items():
        if k not in names:
            continue
        try:
            values[k] = _coerce(k, v)
        except (ValueError, TypeError):
            log.warning("ignoring invalid rag setting %s=%r in settings.json", k, v)
    for name in names:
        env = os.environ.get(f"OAPW_RAG_{name.upper()}")
        if env is not None:
            try:
                values[name] = _coerce(name, env)
            except (ValueError, TypeError):
                log.warning("ignoring invalid env value OAPW_RAG_%s=%r", name.upper(), env)
    values.update(_overrides)
    return replace(RagConfig(), **values)


def override(**values: Any) -> None:
    """Set values for this process (evaluation runs); ``reset()`` clears them."""
    names = {f.name for f in fields(RagConfig)}
    for k, v in values.items():
        if k not in names:
            raise ValueError(f"unknown RAG setting: {k}")
        _overrides[k] = _coerce(k, v)


def reset() -> None:
    _overrides.clear()


def as_dict() -> dict[str, Any]:
    cfg = get()
    return {f.name: getattr(cfg, f.name) for f in fields(RagConfig)}
