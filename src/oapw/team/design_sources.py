"""The knowledge a test design is built from, each piece tagged so cases can say where they came from.

Tags: ``STORY`` (the ticket itself), ``JIRA-n`` (other tickets: related stories and past bugs),
``CODE-n`` (source files: their rules chunk lists validation, errors and permission checks with line
numbers), ``CONF-n`` (wiki pages), ``LEARNED-n`` (lessons the owner approved), ``DOC-n`` (uploads).

What the story names is fetched directly (ticket keys, file paths with line numbers); the rest comes
from several searches aimed at what makes good test cases: rules and validation, errors, permissions
and roles, endpoints, and earlier bugs in the same area. A small model has a small context, so every
piece is trimmed and the whole is kept within a budget.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from oapw.enterprise.code_parser import rule_lines

KIND_TAG = {"story": "STORY", "jira": "JIRA", "code": "CODE", "confluence": "CONF", "learned": "LEARNED"}
KIND_LABEL = {"story": "Story", "jira": "Jira", "code": "Code", "confluence": "Confluence",
              "learned": "Learned", "document": "Document"}
CAPS = {"jira": 5, "code": 8, "confluence": 3, "learned": 2, "document": 2}
BUDGET = 10_000            # characters of source text shown to the model (besides the story)
PER_SOURCE = 1_100

_JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{1,6})\b")
_FILE_REF = re.compile(
    r"(?:(?P<repo>[\w.-]+)/)?(?P<path>(?:[\w.@-]+/)+[\w.@-]+\.(?:tsx?|jsx?|cs|py|java|kt|go|vue|razor|cshtml))"
    r"(?::(?P<a>\d{1,5})(?:\s*[-–]\s*(?P<b>\d{1,5}))?)?")
_DOC_FILES = re.compile(r"\.(md|txt|rst|adoc)$|(^|/)(docs?|documentation)/", re.I)


@dataclass
class Source:
    tag: str
    kind: str
    title: str
    url: str = ""
    ref: str = ""
    text: str = ""
    score: float = 0.0
    why: str = ""                # mentioned in the story | related ticket | earlier bug | rules | search
    meta: dict[str, Any] = field(default_factory=dict)

    def index(self) -> dict[str, Any]:
        return {"tag": self.tag, "kind": self.kind, "title": self.title, "url": self.url, "ref": self.ref,
                "why": self.why}


def story_key(title: str, ticket: str) -> str:
    m = _JIRA_KEY.search(f"{title}\n{ticket[:300]}")
    return m.group(1) if m else ""


def _kind(meta: dict[str, Any]) -> str:
    src = str(meta.get("source", "")).lower()
    return src if src in ("jira", "code", "confluence", "learned") else "document"


def _ref(meta: dict[str, Any]) -> str:
    if meta.get("source") == "code":
        span = ""
        if str(meta.get("line_start", "0")) not in ("", "0"):
            span = f":L{meta.get('line_start')}-{meta.get('line_end')}"
        return f"{meta.get('repo_name', '')}/{meta.get('file_path', '')}{span}"
    return str(meta.get("jira_key") or meta.get("space_key") or "")


def _code_text(text: str, meta: dict[str, Any], limit: int) -> str:
    """A code chunk for the model: the lines that state rules first, then the start of the code."""
    if meta.get("chunk_type") == "rules":
        return text[:limit]
    try:
        first = int(meta.get("line_start") or 1)
    except ValueError:
        first = 1
    body = text.split("\n\n", 1)[-1] if text.startswith("# ") else text
    rules = rule_lines(body, first, limit=12)
    head = ("Rules in this code:\n" + "\n".join(rules) + "\n\n") if rules else ""
    return (head + body)[:limit]


class _Collector:
    def __init__(self, exclude_key: str) -> None:
        self.items: list[Source] = []
        self.seen: set[str] = set()
        self.exclude_key = exclude_key
        self.counts: dict[str, int] = {}

    def add(self, doc_id: str, text: str, meta: dict[str, Any], score: float, why: str, force: bool = False) -> bool:
        kind = _kind(meta)
        if doc_id in self.seen or meta.get("superseded_by") or meta.get("retired"):
            return False
        if kind == "jira" and self.exclude_key and meta.get("jira_key") == self.exclude_key:
            return False                                    # the story itself is STORY, not JIRA-n
        repo_doc = kind == "code" and bool(_DOC_FILES.search(str(meta.get("file_path", ""))))
        if repo_doc and not force and self.counts.get("repo_doc", 0) >= 2:
            return False                                    # specs/READMEs in repos help, but must not crowd out code
        if not force and self.counts.get(kind, 0) >= CAPS.get(kind, 2):
            return False
        self.seen.add(doc_id)
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if repo_doc:
            self.counts["repo_doc"] = self.counts.get("repo_doc", 0) + 1
        title = str(meta.get("title") or doc_id)
        if kind == "code":
            title = f"{meta.get('repo_name', '')}/{meta.get('file_path', '')}" + (
                f" → {meta['name']}" if meta.get("name") and not str(meta["name"]).startswith("__") else
                " (rules)" if meta.get("chunk_type") == "rules" else "")
        body = _code_text(text, meta, PER_SOURCE) if kind == "code" else text[:PER_SOURCE]
        self.items.append(Source(tag="", kind=kind, title=title, url=str(meta.get("url") or ""), ref=_ref(meta),
                                 text=body, score=score, why=why, meta=meta))
        return True


async def gather(ctx: Any, focus: str, ticket: str, title: str, types: list[str]) -> list[Source]:
    """Collect and tag the sources for designing tests of one story. Never raises: no KB, no sources."""
    key = story_key(title, ticket)
    col = _Collector(key)
    store = None
    try:
        if ctx.rag is not None:
            store = ctx.rag._get_store()
    except Exception:
        store = None

    # 1. What the story names: other tickets and code files (with the cited lines).
    text = f"{title}\n{ticket}"
    if store is not None and hasattr(store, "fetch"):
        for other in dict.fromkeys(k for k in _JIRA_KEY.findall(text) if k != key):
            for r in store.fetch({"jira_key": other}, limit=1):
                col.add(r.id, r.text, r.metadata, 1.0, "named in the story", force=True)
        for m in list(_FILE_REF.finditer(text))[:4]:
            path, repo = m.group("path"), m.group("repo")
            # "a/b/c.tsx" may be repo "a" + path "b/c.tsx", or the path "a/b/c.tsx" itself: try both.
            found = []
            if repo:
                found = store.fetch({"$and": [{"file_path": path}, {"repo_name": repo}]}, limit=60) \
                    or store.fetch({"file_path": f"{repo}/{path}"}, limit=60)
            found = found or store.fetch({"file_path": path}, limit=60)
            line = int(m.group("a")) if m.group("a") else 0
            picked = [r for r in found if r.metadata.get("chunk_type") == "rules"]
            if line:
                picked += [r for r in found if _covers(r.metadata, line)][:2]
            else:
                picked += [r for r in found if r.metadata.get("chunk_type") == "file_summary"][:1]
            for r in picked:
                col.add(r.id, r.text, r.metadata, 1.0, "named in the story", force=True)

    # 2. Searches aimed at what test cases need.
    queries: list[tuple[str, str | None, dict | None, int, str]] = [
        (focus, "jira", None, 4, "related ticket"),
        (focus, "jira", {"issue_type": "Bug"}, 2, "earlier bug"),
        (f"{focus} validation rules required length format error message", "code", {"chunk_type": "rules"}, 3, "rules"),
        (focus, "code", None, 4, "code"),
        (f"{focus} permission role authorize access denied", "code", None, 2, "permissions"),
        (focus, "confluence", None, 3, "wiki"),
        (focus, "learned", None, 2, "learned"),
    ]
    if "api" in types:
        queries.insert(4, (f"API endpoint controller route {focus}", "code", None, 3, "endpoint"))
    for query, source, filt, k, why in queries:
        try:
            snippets = await ctx.kb_snippets(query, top_k=k, source=source, where=filt)
        except Exception:
            snippets = []
        for s in snippets:
            col.add(s.id, s.text, s.metadata, s.score, why)

    # 3. Tag in a stable order and keep within the budget (lowest scores dropped first).
    order = ["jira", "code", "confluence", "learned", "document"]
    items = sorted(col.items, key=lambda s: (order.index(s.kind) if s.kind in order else 9, -s.score))
    # Over budget: drop the weakest piece of a kind that has others (never what the story names, never an
    # approved lesson), so every kind keeps its best piece; then shorten what is left.
    while sum(len(s.text) for s in items) > BUDGET:
        spare = [s for s in items if s.why != "named in the story" and s.kind != "learned"
                 and sum(1 for o in items if o.kind == s.kind) > 1]
        if not spare:
            break
        items.remove(min(spare, key=lambda s: s.score))
    total = sum(len(s.text) for s in items)
    if total > BUDGET:
        for s in items:
            s.text = s.text[:max(300, len(s.text) * BUDGET // total)]
    numbers: dict[str, int] = {}
    for s in items:
        numbers[s.kind] = numbers.get(s.kind, 0) + 1
        s.tag = f"{KIND_TAG.get(s.kind, 'DOC')}-{numbers[s.kind]}"
    return items


def _covers(meta: dict[str, Any], line: int) -> bool:
    try:
        return int(meta.get("line_start") or 0) <= line <= int(meta.get("line_end") or 0)
    except ValueError:
        return False


def story_source(title: str, ticket: str) -> Source:
    key = story_key(title, ticket)
    return Source(tag="STORY", kind="story", title=title, ref=key, why="the story under test")


def render(sources: list[Source]) -> str:
    """The sources as the model sees them: a header with the tag, then the trimmed text."""
    if not sources:
        return "(the knowledge base had nothing relevant)"
    out = []
    for s in sources:
        head = f"[{s.tag}] {KIND_LABEL.get(s.kind, s.kind)}: {s.title}"
        edited = str(s.meta.get("last_modified") or s.meta.get("modified") or "")[:10]
        if s.kind == "jira" and s.meta.get("status"):
            head += f" (status {s.meta.get('status')}, {s.meta.get('issue_type', '')})"
        if edited:
            head += f" (last edited {edited})"
        out.append(f"{head}\n{s.text.strip()}")
    return "\n\n".join(out)


def cite(tags: list[str], sources: list[Source], story: Source) -> list[dict[str, Any]]:
    """Tags a case or condition cited, as source records. Unknown tags are dropped, never invented."""
    by_tag = {s.tag: s for s in sources}
    by_tag["STORY"] = story
    out: list[dict[str, Any]] = []
    for raw in tags:
        tag = re.sub(r"[\[\]\s]", "", str(raw)).upper()
        tag = {"TICKET": "STORY", "STORY-1": "STORY"}.get(tag, tag)
        s = by_tag.get(tag)
        if s is not None and tag not in {x["tag"] for x in out}:
            out.append(s.index())
    return out


def summary(sources: list[Source]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in sources:
        counts[s.kind] = counts.get(s.kind, 0) + 1
    return counts
