"""The Database page SQL guard: only a single read-only statement may pass.

The database session is read-only too (default_transaction_read_only), but
the guard is what gives Achal a clear, immediate “not allowed” instead of a
database error — and it is the boundary that keeps a pasted script from
running statement by statement.
"""

from __future__ import annotations

import json

import pytest
from oapw.team import dbquery


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "select count(*) from fca.\"Workers\"",
    "SELECT 1;",
    "  SELECT 1 ;  ",
    "WITH t AS (SELECT 1 AS x) SELECT * FROM t",
    "EXPLAIN SELECT * FROM fca.\"Projects\"",
    "SHOW transaction_read_only",
    "SELECT 'a string with; a semicolon'",
    "SELECT 'delete from x' AS note",          # denied words inside a literal are data
    'SELECT "update" FROM t',                  # …and inside a quoted identifier
    "SELECT 1 -- a comment; with a semicolon\n",
    "SELECT /* block; comment */ 2",
])
def test_validate_sql_accepts_read_only(sql):
    out = dbquery.validate_sql(sql)
    assert out and not out.endswith(";")


@pytest.mark.parametrize("sql", [
    "",
    "   ",
    "INSERT INTO t VALUES (1)",
    "UPDATE t SET x = 1",
    "DELETE FROM t",
    "DROP TABLE t",
    "CREATE TABLE t (x int)",
    "ALTER TABLE t ADD COLUMN y int",
    "TRUNCATE t",
    "GRANT SELECT ON t TO someone",
    "SELECT 1; SELECT 2",                       # one statement at a time
    "SELECT 1; DROP TABLE t",
    "SELECT * INTO backup FROM t",              # SELECT … INTO writes a table
    "WITH t AS (DELETE FROM w RETURNING *) SELECT * FROM t",
    "EXPLAIN ANALYZE SELECT 1",                # EXPLAIN ANALYZE executes
    "SET statement_timeout = 0",
    "COPY t TO STDOUT",
    "VACUUM t",
    "CALL do_something()",
])
def test_validate_sql_rejects_writes_and_scripts(sql):
    with pytest.raises(ValueError):
        dbquery.validate_sql(sql)


def test_validate_sql_strips_one_trailing_semicolon():
    assert dbquery.validate_sql("SELECT 1;") == "SELECT 1"
    assert dbquery.validate_sql("SELECT 1") == "SELECT 1"


def test_envs_stg_disabled_and_databases_known():
    assert dbquery.ENVS["qa"]["enabled"] and dbquery.ENVS["rc"]["enabled"]
    assert not dbquery.ENVS["stg"]["enabled"]  # no ajoshi DB user in STG yet
    assert "freedom" in dbquery.DATABASES


def test_run_query_rejects_stg_and_unknown_database_before_any_network():
    with pytest.raises(ValueError):
        dbquery.run_query("stg", "freedom", "SELECT 1")
    with pytest.raises(ValueError):
        dbquery.run_query("qa", "not-a-db", "SELECT 1")
    with pytest.raises(ValueError):
        dbquery.run_query("prod", "freedom", "SELECT 1")


# ── The MCP tool wraps the identical pipeline (agent-side data check) ───────

def test_mcp_db_query_tool_is_registered():
    from oapw import mcp_team
    fn, _desc, schema = mcp_team.TOOLS["db_query"]
    assert fn is mcp_team.db_query
    assert schema["required"] == ["env", "sql"]
    assert schema["properties"]["env"]["enum"] == ["qa", "rc"]


async def test_mcp_db_query_rejects_writes_and_stg_via_the_same_guard():
    from oapw import mcp_team
    from oapw.mcp_server import ToolError
    with pytest.raises(ToolError):
        await mcp_team.db_query("qa", "DELETE FROM fca.\"Workers\"")
    with pytest.raises(ToolError):
        await mcp_team.db_query("qa", "SELECT 1; DROP TABLE t")
    with pytest.raises(ToolError):
        await mcp_team.db_query("stg", "SELECT 1")


async def test_mcp_db_query_returns_json_rows(monkeypatch):
    from oapw import mcp_team
    monkeypatch.setattr(dbquery, "run_query", lambda env, database, sql: {
        "columns": ["workers"], "rows": [["12264"]], "rowCount": 1,
        "truncated": False, "elapsedMs": 3})
    out = json.loads(await mcp_team.db_query("qa", "SELECT count(*) FROM fca.\"Workers\""))
    assert out["columns"] == ["workers"] and out["rows"] == [["12264"]]


async def test_mcp_db_query_surfaces_sso_expiry_plainly(monkeypatch):
    from oapw import mcp_team
    from oapw.mcp_server import ToolError

    def expired(env, database, sql):
        raise dbquery.SsoExpiredError("Your AWS SSO session has expired. Re-login.")

    monkeypatch.setattr(dbquery, "run_query", expired)
    with pytest.raises(ToolError, match="SSO session has expired"):
        await mcp_team.db_query("qa", "SELECT 1")
