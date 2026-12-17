"""The MCP server Claude Code uses: protocol, tools, and saving a design for the owner's review."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import oapw.team.envs  # noqa: F401  (loaded before any test replaces oapw.project.current)
import pytest
from oapw import mcp_server as m
from oapw.team.design_sources import Source


async def _rpc(*messages):
    replies = []
    lines = [json.dumps(x) for x in messages] + [""]

    async def readline():
        return lines.pop(0) + ("\n" if lines else "")
    await m.serve(reader=readline, write=replies.append)
    return [json.loads(r) for r in replies]


async def test_protocol_handshake_list_and_errors():
    got = await _rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 5, "method": "ping"})
    assert [r["id"] for r in got] == [1, 2, 3, 4, 5]                     # no reply to the notification
    assert got[0]["result"]["protocolVersion"] == "2025-06-18" and "tools" in got[0]["result"]["capabilities"]
    names = [t["name"] for t in got[1]["result"]["tools"]]
    assert names[0] == "story_context" and {"kb_search", "kb_fetch", "sources_read", "more_output", "ask_kb",
                                              "save_test_design"} <= set(names)
    assert {"run_start", "test_start", "browser_click", "test_finish", "review_save", "bug_draft"} <= set(names)
    assert all(t["inputSchema"]["type"] == "object" for t in got[1]["result"]["tools"])
    assert got[2]["result"]["isError"] is True
    assert got[3]["error"]["code"] == -32601 and got[4]["result"] == {}


async def test_bad_json_and_bad_arguments():
    replies = []
    lines = ["not json\n", json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                       "params": {"name": "ask_kb", "arguments": {"wrong": 1}}}) + "\n", ""]

    async def readline():
        return lines.pop(0)
    await m.serve(reader=readline, write=replies.append)
    first, second = (json.loads(r) for r in replies)
    assert first["error"]["code"] == -32700
    assert second["result"]["isError"] and "Bad arguments" in second["result"]["content"][0]["text"]


async def test_long_output_comes_in_parts_and_nothing_is_lost(monkeypatch):
    text = "".join(f"line {i:05d}\n" for i in range(3000))           # about 33 KB

    async def big(**_):
        return text
    monkeypatch.setitem(m.all_tools(), "ask_kb", (big, "", {}))
    got, err = await m.call("ask_kb", {})
    parts = []
    while True:
        assert not err and len(got) <= m.OUTPUT_LIMIT
        found = __import__("re").search(r'more_output\(id="(R\w+)"\)', got)
        parts.append(got.split("\n\n[")[0] if found else got.removesuffix("\n\n(end)"))
        if not found:
            break
        got, err = await m.call("more_output", {"id": found.group(1)})
    assert "".join(parts) == text and len(parts) >= 4
    again, err = await m.call("more_output", {"id": found.group(1) if found else "R000000"})
    assert err


async def test_story_sources_are_listed_then_read_in_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "_folder", lambda: tmp_path)
    sources = [Source(tag=f"CODE-{i}", kind="code", title=f"web/file{i}.ts", id=f"code:web:file{i}.ts",
                      text=f"rules of file {i} " * 200, why="code") for i in range(1, 9)]
    m._designs.clear()
    m._designs["ABC-1"] = m._Design("ABC-1", "Notes", "", sources)
    seen, page = [], 1
    while True:
        out, err = await m.call("sources_read", {"story": "ABC-1", "page": page})
        assert not err and len(out) <= m.OUTPUT_LIMIT
        seen += __import__("re").findall(r"^\[(CODE-\d+)\]", out, __import__("re").M)
        if "(last page)" in out:
            break
        page += 1
    assert seen == [f"CODE-{i}" for i in range(1, 9)] and page > 1
    out, err = await m.call("sources_read", {"story": "ABC-1", "tags": ["code-2", "[CODE-9]"]})
    assert "[CODE-2]" in out and "Not sources of ABC-1: CODE-9" in out
    out, err = await m.call("sources_read", {"story": "ABC-1", "page": 99})
    assert err
    assert m._index_line(sources[0]).startswith("- [CODE-1] web/file1.ts (code,")


async def test_search_needs_the_story_first(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "_folder", lambda: tmp_path)
    m._designs.clear()
    text, err = await m.call("kb_search", {"story": "ABC-9", "query": "rules"})
    assert err and "story_context" in text


async def test_saving_a_design_cites_real_sources_fills_data_and_asks_the_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "_folder", lambda: tmp_path)
    monkeypatch.setattr(m, "_environment", lambda name="": NS(name="qa"))
    monkeypatch.setattr("oapw.project.current", lambda: NS(known_for=lambda env: {"project_id": ("P-1", "a test project")}))
    cards = []
    monkeypatch.setattr("oapw.team.approvals.ask", lambda *a, **k: cards.append((a, k)) or "Q1")
    sources = [Source(tag="JIRA-1", kind="jira", title="Notes limit", id="jira:ABC-2"),
               Source(tag="CODE-1", kind="code", title="web/NotesForm.tsx", id="code:web:NotesForm.tsx#x")]
    m._designs.clear()
    m._designs["ABC-1"] = NS(key="ABC-1", title="Notes", ticket="JIRA ABC-1: Notes", sources=sources)
    design = {"summary": "Notes length rules", "open_questions": ["Is 4000 inclusive?"], "cases": [
        {"title": "Notes at the limit save", "priority": "high", "role": "admin",
         "steps": ["Open notes", "Type {{note}}", "Save"], "criteria": ["Saved without error"],
         "sources": ["JIRA-1", "CODE-1", "CODE-99"],
         "data": [{"name": "note", "kind": "input", "rule": "length:4000"},
                  {"name": "project_id", "kind": "existing"}, {"name": "worker_id", "kind": "existing"}]},
        {"title": "No criteria: dropped", "steps": ["x"]}]}
    text, err = await m.call("save_test_design", {"story": "abc-1", "design": design})
    assert not err, text
    saved = json.loads(next(tmp_path.glob("ABC-1-*.json")).read_text())
    case = saved["cases"][0]
    assert len(saved["cases"]) == 1 and case["id"] == "TC1"
    assert [s["tag"] for s in case["sources"]] == ["JIRA-1", "CODE-1"]
    data = {d["name"]: d for d in case["data"]}
    assert len(data["note"]["value"]) == 4000 and data["note"]["source"] == "generated"
    assert data["project_id"]["value"] == "P-1" and data["worker_id"]["source"] == "missing"
    assert "CODE-99" in text and "worker_id" in text and "Q1" in text
    (args, kwargs), = cards
    assert args[0] == "question" and "1 test cases for ABC-1" in args[3] and "Is 4000 inclusive?" in args[3]
    assert next(tmp_path.glob("ABC-1-*.md")).read_text().startswith("# Test design: ABC-1 Notes")


async def test_a_design_without_usable_cases_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "_folder", lambda: tmp_path)
    m._designs.clear()
    m._designs["ABC-1"] = NS(key="ABC-1", title="Notes", ticket="", sources=[])
    text, err = await m.call("save_test_design", {"story": "ABC-1", "design": {"cases": [{"title": "t"}]}})
    assert err and "acceptance criteria" in text
    text, err = await m.call("save_test_design", {"story": "ABC-1", "design": {"cases": "nope"}})
    assert err and "format" in text


def test_only_test_environments_are_offered(monkeypatch):
    envs = [NS(name="qa"), NS(name="staging")]
    monkeypatch.setattr("oapw.project.current", lambda: NS(test_environments=envs))
    assert m._environment().name == "qa" and m._environment("STAGING").name == "staging"
    with pytest.raises(m.ToolError, match="not a test environment"):
        m._environment("prod")


async def test_sources_are_read_whole_from_the_saved_copy(monkeypatch, tmp_path):
    from oapw.knowledge import tickets
    monkeypatch.setattr(m, "_folder", lambda: tmp_path)
    monkeypatch.setattr(tickets, "_db_path", lambda: tmp_path / "raw.sqlite3")
    body = "## Description\n\nWorkers sign missing forms.\n\n## Acceptance Criteria\n\n- AC1 shows the forms\n- AC2 hides signed ones"
    tickets.save([tickets.Record("jira:ABC-2", "jira", "ABC-2", "JIRA ABC-2: Forms", body, {"jira_key": "ABC-2"})])
    short = Source(tag="JIRA-1", kind="jira", title="ABC-2", id="jira:ABC-2", text="JIRA ABC-2: Forms\n\n## Description",
                   meta={"jira_key": "ABC-2"})
    m._designs.clear()
    d = m._Design("ABC-1", "Story", "", [short])
    m._designs["ABC-1"] = d
    out, err = await m.call("sources_read", {"story": "ABC-1", "tags": ["JIRA-1"]})
    assert not err and "AC2 hides signed ones" in out
    out, err = await m.call("sources_read", {"story": "ABC-1"})
    assert "AC1 shows the forms" in out
    assert "Shortened above: JIRA-1" in m._shortened_hint(d, ["JIRA-1"])
    assert m._shortened_hint(d, []) == ""
