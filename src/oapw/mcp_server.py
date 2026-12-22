"""The QA Agent Team as an MCP server, so Claude Code's own agents can design tests from the knowledge base.

``qa-team mcp`` speaks the Model Context Protocol over stdio (newline-delimited JSON-RPC 2.0). Claude
Code starts it from the repository's ``.mcp.json``; the subagents in ``.claude/agents`` use its tools.
The thinking runs in Claude Code (on the owner's Claude plan); this server gives it what only this app
has: the project's knowledge base (Voyage search, keyword search, reranking), its environments, roles
and test data, and the owner's approvals.

Tools:
  story_context     the story, the project's test environments, roles, known test data and data
                    rules, and the tagged sources the app gathers for a design (STORY, JIRA-n, CODE-n …)
  kb_search         search the knowledge base; new results are tagged and can be cited
  kb_fetch          a ticket or a code file (with its rules chunk) by key or path; tagged too
  ask_kb            sources for a question, numbered, for answers with citations
  save_test_design  check a design, keep only real citations, fill its test data the way the app does,
                    save it in the project folder and open an approval card for the owner

and, from ``mcp_team``, runs (start, status, evidence), policy-guarded browser sessions, the reviewer's
verdicts, bug drafts, knowledge proposals, Jira comments, bug re-tests, automation and the audit.

Nothing here reaches production: only the project's test environments are listed, and saving a design
runs nothing. Secrets never leave the keyring (test users are listed by name and role only).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

PROTOCOL = "2025-06-18"
SERVER = {"name": "qa-team", "version": "1"}
# Claude Code hands a long tool result to a subagent as a file it may not be able to open (about 50 KB was
# cut to its first 2 KB), so every result stays under OUTPUT_LIMIT; the rest is kept and read with
# more_output, and story_context lists its sources (read with sources_read) instead of including them.
OUTPUT_LIMIT = 8_000           # characters a tool returns in one call
SOURCE_BUDGET = 40_000         # characters of tagged sources gathered for a design (read in pages)
PAGE = 7_000                   # characters of sources in one sources_read page
SOURCES = ["any", "jira", "code", "confluence", "learned", "document"]


# ── The knowledge base, as the app's designer sees it ────────────────────────

class _Context:
    """The parts of an agent context that design_sources uses."""

    def __init__(self) -> None:
        from oapw.knowledge.rag import get_rag_retriever
        self.rag = get_rag_retriever()
        self.llm = None

    async def kb_snippets(self, query: str, top_k: int | None = None, source: str | None = None,
                          where: dict | None = None) -> list[Any]:
        return await self.rag.retrieve(query, source=source, top_k=top_k or 6, where=where)


def _limits() -> Any:
    from oapw.team.design_sources import LARGE, Limits
    return Limits(LARGE.caps, SOURCE_BUDGET, 2_500, 4, 3, 12)


class _Design:
    """One story being designed: its text and the tagged sources found so far."""

    def __init__(self, key: str, title: str, ticket: str, sources: list[Any]) -> None:
        from oapw.team.design_sources import Book
        self.key, self.title, self.ticket, self.sources = key, title, ticket, sources
        self.book = Book(_Context(), self.sources, title, ticket, _limits())
        self.full: dict[str, str] = {}             # source id → its whole text (see _full)


def _full(d: _Design, src: Any) -> str:
    """A source's whole text: a ticket or page from the saved full copy, any other entry as stored.

    Sources are gathered shortened (about 2,500 characters each) and tickets and pages are indexed in
    chunks, so a design's source can stop mid-sentence; the subagents read the whole thing.
    """
    if src.id in d.full:
        return d.full[src.id]
    text = src.text
    try:
        from oapw.knowledge import tickets
        meta = src.meta or {}
        record = None
        if src.kind == "jira" and meta.get("jira_key"):
            record = tickets.get_record(f"jira:{meta['jira_key']}")
        elif src.kind == "confluence" and meta.get("confluence_id"):
            record = tickets.get_record(f"confluence:{meta['confluence_id']}")
        if record is not None:
            text = f"{record.header}\n\n{record.body}".strip()
        elif src.id:
            got = _Context().rag._get_store()._get_collection().get(ids=[src.id], include=["documents"])
            docs = got.get("documents") or []
            if docs and docs[0] and len(docs[0]) > len(text):
                text = docs[0]
    except Exception:
        pass
    d.full[src.id] = text
    return text


def _whole(d: _Design, sources: list[Any]) -> list[Any]:
    from dataclasses import replace
    return [replace(x, text=_full(d, x)) for x in sources]


def _shortened_hint(d: _Design, tags: list[str]) -> str:
    cut = [x.tag for x in d.sources if x.tag in tags and len(_full(d, x)) > len(x.text) + 20]
    return (f"\n\nShortened above: {', '.join(cut)}. Read them whole with "
            f"sources_read(story, tags={cut}).") if cut else ""


_designs: dict[str, _Design] = {}


def _folder() -> Path:
    from oapw.project import current
    project = current()
    if project is None:
        raise ToolError("No active project: run `qa-team project use <name>` first.")
    path = Path(project.folder) / "designs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _save_sources(d: _Design) -> None:
    data = {"key": d.key, "title": d.title, "ticket": d.ticket, "sources": [asdict(s) for s in d.sources]}
    (_folder() / f"{d.key}.sources.json").write_text(json.dumps(data))


_STORY_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")


def _story_key(story: str) -> str:
    """Validate a story key before it is ever used in a path (issue #19):
    ``../../x`` must not become a filename outside the designs folder."""
    key = (story or "").strip().upper()
    if not _STORY_KEY.match(key):
        raise ToolError(f"'{story}' is not a story key (expected e.g. ABC-123).")
    return key


def _load_design(key: str) -> _Design:
    key = _story_key(key)
    if key in _designs:
        return _designs[key]
    path = _folder() / f"{key}.sources.json"
    if not path.exists():
        raise ToolError(f"Call story_context for {key} first.")
    from oapw.team.design_sources import Source
    data = json.loads(path.read_text())
    d = _Design(key, data["title"], data["ticket"], [Source(**s) for s in data["sources"]])
    _designs[key] = d
    return d


class ToolError(Exception):
    pass


def _environment(name: str = "") -> Any:
    from oapw.project import current
    project = current()
    envs = project.test_environments if project else []
    if not envs:
        raise ToolError("The project has no test environment (production is never used).")
    if name:
        for e in envs:
            if e.name.lower() == name.lower():
                return e
        raise ToolError(f"'{name}' is not a test environment of this project: {', '.join(e.name for e in envs)}")
    return envs[0]


# ── Tools ─────────────────────────────────────────────────────────────────────

async def story_context(story: str, environment: str = "") -> str:
    from oapw.project import current
    from oapw.team import case_data, design_sources
    from oapw.team.agents.orchestrator import fetch_ticket
    key = _story_key(story)
    ticket = await fetch_ticket(key)
    if not ticket:
        raise ToolError(f"{key} is not in the knowledge base and could not be fetched from Jira.")
    first = ticket.split("\n", 1)[0]
    title = first.split(":", 1)[1].strip() if first.startswith("JIRA ") and ":" in first else first
    sources = await design_sources.gather(_Context(), title, ticket, title, ["functional", "api"], _limits())
    d = _Design(key, title, ticket, sources)
    _designs[key] = d
    _save_sources(d)

    project, env = current(), _environment(environment)
    if project is None:
        raise ToolError("No active project: run `qa-team project use <name>` first.")
    lines = [f"# {key}: {title}", "", "## The story", ticket.strip(), ""]
    lines += ["## Test environments (production is never tested)"]
    for e in project.test_environments:
        urls = ", ".join(f"{k}: {v}" for k, v in e.services.items())
        lines.append(f"- {e.name}{' (default)' if e.name == env.name else ''}: {urls}")
    lines += ["", f"## Roles and test users in {env.name} (passwords stay in the keyring)"]
    for r in project.roles:
        users = [p.name for p in project.personas_for(env.name) if (p.role or p.name) == r.name]
        line = f"- {r.name}" + (f": {r.description}" if r.description else "")
        if r.can_access:
            line += f" | can reach: {', '.join(r.can_access[:12])}"
        if r.cannot_access:
            line += f" | must not reach: {', '.join(r.cannot_access[:12])}"
        lines.append(line + (f" | users: {', '.join(users)}" if users else " | no test user here"))
    known = project.known_for(env.name)
    lines += ["", f"## Known test data in {env.name} (records that already exist; use these names)"]
    lines += [f"- {k}: {desc or 'no description'}" for k, (_, desc) in sorted(known.items())] or ["- none saved yet"]
    lines += ["", "## Data rules for generated inputs (DataNeed.rule)"]
    lines += [f"- {k}: {v}" for k, v in case_data.RULES.items()]
    whole = _whole(d, sources)
    total = sum(len(x.text) for x in whole)
    lines += ["", f"## Sources: {len(sources)} tagged, about {total // 1000 + 1} KB "
              f"({_pages(whole)} pages of sources_read). Cite these tags; read them before designing:",
              *[_index_line(x) for x in whole],
              "", "Read them all with sources_read(story, page=1), page=2 …, or only some with "
              "sources_read(story, tags=[…]). Search for more with kb_search / kb_fetch."]
    return "\n".join(lines)


def _index_line(src: Any) -> str:
    return f"- [{src.tag}] {src.title[:110]} ({src.why}, {len(src.text) // 100 / 10:.1f} KB)"


def _page_split(sources: list[Any]) -> list[list[Any]]:
    pages: list[list[Any]] = [[]]
    size = 0
    for src in sources:
        n = len(src.text) + 200
        if pages[-1] and size + n > PAGE:
            pages.append([])
            size = 0
        pages[-1].append(src)
        size += n
    return pages


def _pages(sources: list[Any]) -> int:
    return len(_page_split(sources)) if sources else 0


async def sources_read(story: str, page: int = 1, tags: list[str] | None = None) -> str:
    """The story's tagged sources in full: one page at a time, or the tags asked for."""
    from oapw.team.design_sources import render
    d = _load_design(story)
    if tags:
        want = {t.strip("[] ").upper() for t in tags}
        chosen = [x for x in d.sources if x.tag.upper() in want]
        missing = sorted(want - {x.tag.upper() for x in chosen})
        out = render(_whole(d, chosen)) if chosen else "None of those tags is a source of this story."
        return out + (f"\n\nNot sources of {d.key}: {', '.join(missing)}" if missing else "")
    pages = _page_split(_whole(d, d.sources))
    if not d.sources:
        return "This story has no knowledge-base sources yet: search with kb_search."
    if not 1 <= page <= len(pages):
        raise ToolError(f"page is 1 to {len(pages)}")
    head = f"Sources page {page} of {len(pages)} ({', '.join(x.tag for x in pages[page - 1])})"
    tail = f"\n\nNext: sources_read(story, page={page + 1})" if page < len(pages) else "\n\n(last page)"
    return f"{head}\n\n{render(pages[page - 1])}{tail}"


async def kb_search(story: str, query: str, source: str = "any", bugs_only: bool = False, top_k: int = 6) -> str:
    d = _load_design(story)
    if source not in SOURCES:
        raise ToolError(f"source is one of {', '.join(SOURCES)}")
    before = {x.tag for x in d.sources}
    out = await d.book.search(query, source, bugs_only, top_k)
    _save_sources(d)
    return out + _shortened_hint(d, [x.tag for x in d.sources if x.tag not in before])


async def kb_fetch(story: str, ref: str) -> str:
    d = _load_design(story)
    before = {x.tag for x in d.sources}
    out = await d.book.fetch(ref)
    _save_sources(d)
    return out + _shortened_hint(d, [x.tag for x in d.sources if x.tag not in before])


async def ask_kb(question: str, source: str = "any", top_k: int = 6) -> str:
    from oapw.knowledge.rag import get_rag_retriever
    if source not in SOURCES:
        raise ToolError(f"source is one of {', '.join(SOURCES)}")
    found = await get_rag_retriever().retrieve(question, source=None if source == "any" else source,
                                               top_k=max(1, min(top_k, 10)), answer=True)
    if not found:
        return "Nothing in the knowledge base matches this question. Answer: I don't know based on the available documents."
    return "\n\n".join(f"[{i}] {s.title} ({s.source}{', ' + s.url if s.url else ''})\n{s.text[:1200]}"
                       for i, s in enumerate(found, 1))


async def save_test_design(story: str, design: dict[str, Any], environment: str = "") -> str:
    from pydantic import ValidationError

    from oapw.project import current
    from oapw.team import approvals, case_data, design_sources
    from oapw.team.agents.models import CaseSource, TestDesign
    d = _load_design(story)
    try:
        parsed = TestDesign.model_validate(design)
    except ValidationError as exc:
        raise ToolError(f"The design does not match the format: {exc}") from exc
    cases = [c for c in parsed.cases if c.criteria or c.api]
    if not cases:
        raise ToolError("No usable cases: every case needs acceptance criteria (or an API check).")
    env = _environment(environment)
    project = current()
    known = project.known_for(env.name) if project else {}
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    story_src = design_sources.story_source(d.title, d.ticket)
    invented: set[str] = set()
    out = []
    for i, case in enumerate(cases, 1):
        case.id = f"TC{i}"
        if case.type == "api" and case.api is None:
            case.type = "functional"
        tags = [str(t.tag) for t in case.sources]
        cited = design_sources.cite(tags, d.sources, story_src)
        invented |= {t for t in tags if t.strip("[] ").upper() not in {c["tag"] for c in cited}}
        case.sources = [CaseSource(**s) for s in cited]
        case.kb_refs = [s.title for s in case.sources if s.kind != "story"][:6]
        out.append(case_data.resolve(case, env=env.name, known=known, run_tag=f"qa-{d.key.lower()}"))
    missing = sorted({(n.name, n.about) for c in out for n in case_data.missing(c)})
    record = {"story": d.key, "title": d.title, "environment": env.name, "designed_by": "Claude Code",
              "saved": stamp, "summary": parsed.summary, "open_questions": parsed.open_questions,
              "cases": [c.model_dump() for c in out],
              "sources": [story_src.index()] + [s.index() for s in d.sources]}
    folder = _folder()
    path = folder / f"{d.key}-{stamp}.json"
    path.write_text(json.dumps(record, indent=1))
    md = folder / f"{d.key}-{stamp}.md"
    md.write_text(_markdown(record))
    counts = {k: sum(1 for c in out if c.priority == k) for k in ("high", "medium", "low")}
    body = (f"{len(out)} test cases for {d.key} ({counts['high']} high, {counts['medium']} medium, "
            f"{counts['low']} low), designed in Claude Code from the knowledge base.\n\n{parsed.summary}\n\n"
            + "\n".join(f"- {c.id} [{c.priority}] {c.title}" for c in out)
            + (f"\n\nTest data still needed: {', '.join(n for n, _ in missing)}" if missing else "")
            + ("\n\nOpen questions:\n" + "\n".join(f"- {q}" for q in parsed.open_questions)
               if parsed.open_questions else "")
            + f"\n\nFull design: {md}")
    card = approvals.ask("question", "claude_code_designer", f"Review test design for {d.key}", body,
                         ["Approve the design", "Needs changes"], rec=1,
                         payload={"design": str(path)}, dedupe_key=f"claude-design:{d.key}:{stamp}")
    note = [f"Saved {len(out)} cases to {md}", f"Approval card {card} is waiting for the owner."]
    if invented:
        note.append(f"Dropped citations that are not in the sources: {', '.join(sorted(invented))}")
    if missing:
        note.append("Test data nobody has yet (add it as known test data, or design it as an input): "
                    + "; ".join(f"{n} ({a})" if a else n for n, a in missing))
    return "\n".join(note)


def _markdown(record: dict[str, Any]) -> str:
    lines = [f"# Test design: {record['story']} {record['title']}", "",
             f"Environment: {record['environment']} · designed by {record['designed_by']} · {record['saved']}", "",
             record["summary"] or "", ""]
    for c in record["cases"]:
        lines += [f"## {c['id']} [{c['priority']}, {c['type']}] {c['title']}"]
        if c.get("role"):
            lines.append(f"Role: {c['role']}")
        if c.get("preconditions"):
            lines.append(f"Preconditions: {c['preconditions']}")
        if c.get("steps"):
            lines += ["", "Steps:"] + [f"{i}. {s}" for i, s in enumerate(c["steps"], 1)]
        if c.get("criteria"):
            lines += ["", "Expected:"] + [f"- {x}" for x in c["criteria"]]
        if c.get("data"):
            lines += ["", "Test data:"] + [f"- {x['name']}: {x['value'] or '(missing)'} ({x['source']})"
                                           for x in c["data"]]
        if c.get("sources"):
            lines += ["", "Sources: " + ", ".join(f"{s['tag']} {s['title']}" for s in c["sources"])]
        lines.append("")
    if record["open_questions"]:
        lines += ["## Open questions"] + [f"- {q}" for q in record["open_questions"]]
    return "\n".join(lines)


# ── Tool definitions ──────────────────────────────────────────────────────────

_STORY = {"type": "string", "description": "The story's Jira key, e.g. ABC-123"}
_ENV = {"type": "string", "description": "A test environment of the project (default: the first)"}
TOOLS: dict[str, tuple[Any, str, dict[str, Any]]] = {
    "story_context": (story_context, (
        "Start here for a story. Returns the story, the project's test environments, roles and test users "
        "(names only), known test data, the rules for generated test data, and the list of knowledge-base "
        "sources the app gathers for its tests, each with a tag (JIRA-1, CODE-3, CONF-2 …): read them with "
        "sources_read."),
        {"type": "object", "properties": {"story": _STORY, "environment": _ENV}, "required": ["story"]}),
    "kb_search": (kb_search, (
        "Search the project's knowledge base (Jira, code, Confluence, documents, approved lessons) for what "
        "the sources do not cover yet: validation rules, error messages, permissions, related bugs. "
        "New results are tagged so test cases can cite them."),
        {"type": "object", "properties": {
            "story": _STORY, "query": {"type": "string"},
            "source": {"type": "string", "enum": SOURCES, "default": "any"},
            "bugs_only": {"type": "boolean", "default": False},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 6}},
         "required": ["story", "query"]}),
    "kb_fetch": (kb_fetch, (
        "Fetch a ticket (ABC-123) or a code file (repo/path/file.ts, optionally :line) from the knowledge "
        "base, including the file's rules chunk (validation, errors, permission checks). Tagged for citing."),
        {"type": "object", "properties": {"story": _STORY, "ref": {"type": "string"}},
         "required": ["story", "ref"]}),
    "sources_read": (sources_read, (
        "The story's tagged sources in full (story_context lists them): page by page, or only the tags given."),
        {"type": "object", "properties": {"story": _STORY, "page": {"type": "integer", "minimum": 1, "default": 1},
                                          "tags": {"type": "array", "items": {"type": "string"}}},
         "required": ["story"]}),
    "more_output": (lambda **a: more_output(**a), (          # defined below, with call()
        "The next part of a tool result that was too long for one reply (its id is given at the cut)."),
        {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}),
    "ask_kb": (ask_kb, (
        "Numbered sources from the knowledge base for a question, for answers that cite them like [1]. "
        "Returns nothing when the knowledge base does not cover the question."),
        {"type": "object", "properties": {
            "question": {"type": "string"},
            "source": {"type": "string", "enum": SOURCES, "default": "any"},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 6}},
         "required": ["question"]}),
    "save_test_design": (save_test_design, (
        "Save the finished test design for the owner's review. The design is an object: summary, cases "
        "(title, type functional|api, priority high|medium|low, role, preconditions, steps, criteria, "
        "sources: list of tags, data: list of {name, about, kind input|existing, rule, value}), "
        "open_questions. Citations not in the sources are dropped; test data is filled as the app does."),
        {"type": "object", "properties": {"story": _STORY, "environment": _ENV,
                                          "design": {"type": "object"}},
         "required": ["story", "design"]}),
}


async def call(name: str, args: dict[str, Any]) -> tuple[Any, bool]:
    """(text or content blocks, is_error) of one tool call."""
    tools = all_tools()
    if name not in tools:
        return f"Unknown tool {name}", True
    fn = tools[name][0]
    try:
        out = await fn(**args)
    except ToolError as exc:
        return str(exc), True
    except TypeError as exc:
        return f"Bad arguments for {name}: {exc}", True
    except Exception as exc:
        return f"{name} failed: {type(exc).__name__}: {exc}"[:1000], True
    if isinstance(out, str) and len(out) > OUTPUT_LIMIT:
        out = _keep_rest(out)
    elif isinstance(out, list):
        for block in out:
            if block.get("type") == "text" and len(block["text"]) > OUTPUT_LIMIT:
                block["text"] = _keep_rest(block["text"])
    return out, False


_rest: dict[str, str] = {}


def _keep_rest(text: str) -> str:
    """The first part of a long result; the rest is kept for more_output (nothing is lost)."""
    room = OUTPUT_LIMIT - 120                       # the part plus its marker stays under OUTPUT_LIMIT
    cut = text.rfind("\n", 0, room)
    cut = cut if cut > room // 2 else room
    key = "R" + uuid.uuid4().hex[:6]
    _rest[key] = text[cut:]
    while len(_rest) > 50:
        _rest.pop(next(iter(_rest)))
    return text[:cut] + f"\n\n[{len(text) - cut} more characters: call more_output(id=\"{key}\") for the next part]"


async def more_output(id: str) -> str:
    rest = _rest.pop(id.strip(), None)
    if rest is None:
        raise ToolError("Nothing left for that id (each part is returned once).")
    return _keep_rest(rest) if len(rest) + 130 > OUTPUT_LIMIT else rest + "\n\n(end)"


# ── JSON-RPC over stdio ───────────────────────────────────────────────────────

async def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        return None                                    # a notification (initialized, cancelled …)
    if method == "initialize":
        asked = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result: dict[str, Any] = {"protocolVersion": asked, "capabilities": {"tools": {}}, "serverInfo": SERVER,
                                  "instructions": "The QA Agent Team's knowledge base and approvals. "
                                                  "Start a test design with story_context."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (_, d, s) in all_tools().items()]}
    elif method == "tools/call":
        params = message.get("params") or {}
        out, is_error = await call(str(params.get("name", "")), dict(params.get("arguments") or {}))
        content = out if isinstance(out, list) else [{"type": "text", "text": str(out)}]
        result = {"content": content, "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


async def serve(reader: Any = None, write: Any = None) -> None:
    """Read one JSON-RPC message a line from stdin, answer on stdout. Logs go to stderr only."""
    import os
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
    loop = asyncio.get_running_loop()
    readline = reader or (lambda: loop.run_in_executor(None, sys.stdin.readline))
    out = write or (lambda text: (sys.stdout.write(text + "\n"), sys.stdout.flush()))
    while True:
        line = await readline()
        if not line:
            return
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            out(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}))
            continue
        reply = await handle(message)
        if reply is not None:
            out(json.dumps(reply))


def all_tools() -> dict[str, tuple[Any, str, dict[str, Any]]]:
    """The knowledge-base tools plus the run, browser, review, bug, automation and audit tools (mcp_team),
    joined on first use (mcp_team imports this module)."""
    if "run_start" not in TOOLS:
        from oapw import mcp_team
        TOOLS.update(mcp_team.TOOLS)
    return TOOLS
