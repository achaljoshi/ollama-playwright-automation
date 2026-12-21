"""Duplicate check before a bug is filed: is this already an open bug in Jira?

Two sources, merged and ranked by meaning (embeddings), not by words alone:
  * the knowledge base (synced Jira issues of type Bug), already scored by similarity;
  * a live Jira search of open bugs whose text shares the draft's key words, so a bug raised this
    morning is found even before the next knowledge-base sync.

The owner then chooses on the card: file a new bug, add the evidence to the existing one as a
comment, or drop it. Nothing is filed or commented without that answer.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from oapw.team.agents.base import AgentContext

SHOW_SCORE = 0.6         # list it as a possible duplicate
LIKELY_SCORE = 0.85      # recommend "add as a comment" instead of a new bug
_STOP = set("""a an the and or of to in on for with is are was were be been not no it its this that
from as at by into when then than after before can cannot should does do did has have had but if
page shows show shown error fails failed failing works working""".split())


def keywords(text: str, limit: int = 6) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", re.sub(r"^\[[^\]]*\]\s*", "", text))
    out: list[str] = []
    for w in words:
        lw = w.lower()
        if lw not in _STOP and lw not in out:
            out.append(lw)
    return out[:limit]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _overlap(a: str, b: str) -> float:
    wa, wb = set(keywords(a, 30)), set(keywords(b, 30))
    return len(wa & wb) / max(1, min(len(wa), len(wb))) if wa and wb else 0.0


async def _score(draft: str, candidates: list[dict[str, Any]]) -> None:
    """Score EVERY candidate with the configured embedding backend
    (issue #25): KB candidates used to keep their retrieval score while
    live-Jira candidates got an embedding score — two incomparable scales
    merged under one threshold."""
    try:
        from oapw.knowledge.embeddings import get_embedding_service
        svc = get_embedding_service()
        base = await svc.embed(draft)
        for c in candidates:
            c["score"] = round(max(0.0, _cosine(base, await svc.embed(c["summary"] + "\n" + c.get("text", "")[:400]))), 3)
    except Exception:
        for c in candidates:
            c["score"] = round(_overlap(draft, c["summary"] + " " + c.get("text", "")), 3)


async def live_jira(summary: str, project_key: str = "", limit: int = 8) -> list[dict[str, Any]]:
    from oapw.team.stories import jira_search
    words = keywords(summary)
    if not words:
        return []
    text = " ".join(words).replace('"', "")
    jql = f'issuetype = Bug AND statusCategory != Done AND text ~ "{text}"'
    if project_key:
        jql = f'project = "{project_key}" AND {jql}'
    try:
        issues, site = await jira_search(jql + " ORDER BY updated DESC", ["summary", "status", "description"], limit)
    except Exception:
        # "text ~" with many words can match nothing; retry with the three most telling words, OR-ed
        try:
            any_of = " OR ".join(f'text ~ "{w}"' for w in words[:3])
            jql2 = (f'project = "{project_key}" AND ' if project_key else "") + \
                f"issuetype = Bug AND statusCategory != Done AND ({any_of}) ORDER BY updated DESC"
            issues, site = await jira_search(jql2, ["summary", "status", "description"], limit)
        except Exception:
            return []
    out = []
    for i in issues:
        f = i.get("fields", {})
        out.append({"key": i["key"], "summary": f.get("summary", ""), "status": (f.get("status") or {}).get("name", ""),
                    "url": f"{site}/browse/{i['key']}", "source": "jira", "score": None,
                    "text": _adf_text(f.get("description"))[:600]})
    return out


def _adf_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return (node.get("text") or "") + " ".join(_adf_text(c) for c in node.get("content", []) or [])
    if isinstance(node, list):
        return " ".join(_adf_text(c) for c in node)
    return ""


async def find(ctx: AgentContext, summary: str, detail: str) -> list[dict[str, Any]]:
    """Likely duplicates of a bug draft, best first (only those at or above SHOW_SCORE)."""
    from oapw.project import current
    project = current()
    draft = f"{summary}\n{detail}"
    found: dict[str, dict[str, Any]] = {}
    for s in await ctx.kb_snippets(draft, top_k=6, source="jira"):
        if "bug" not in str(s.metadata.get("issue_type", "")).lower():
            continue
        key = s.metadata.get("jira_key") or s.id.removeprefix("jira:")
        status = str(s.metadata.get("status", ""))
        # Same exclusion as the live side (statusCategory != Done), plus
        # terminal-by-name states the KB snapshot may carry (issue #25).
        if str(s.metadata.get("status_category", "")).lower() == "done" or status.lower() in (
                "done", "closed", "resolved", "won't fix", "wont fix", "duplicate", "rejected"):
            continue
        found[key] = {"key": key, "summary": s.metadata.get("title") or s.title, "status": status,
                      "url": s.url, "source": "knowledge base", "score": round(s.score, 3),
                      "text": (getattr(s, "text", "") or "")[:600]}
    if project and project.connectors_of("jira", enabled_only=True):
        for c in await live_jira(summary, project.bugs.project_key):
            found.setdefault(c["key"], c)
    candidates = list(found.values())
    await _score(draft, candidates)
    ranked = sorted((c for c in candidates if c["score"] >= SHOW_SCORE), key=lambda c: -c["score"])
    for c in ranked:
        c.pop("text", None)
    return ranked[:3]
