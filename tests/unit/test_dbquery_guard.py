"""The Database page: project-owned settings and the read-only SQL guard.

Nothing about any project lives in oapw.team.dbquery: a project sets its
databases up in ``databases.json`` in its own folder, and without that file
the page and the agents' data check are off. The SQL guard gives a clear,
immediate "not allowed" instead of a database error, and it is the boundary
that keeps a pasted script from running statement by statement. The
database session is read-only too (default_transaction_read_only).
"""

from __future__ import annotations

import json

import pytest
from oapw import project as projects
from oapw.core.config import reset_config
from oapw.team import dbquery

CONFIG = {
    "auth": "password",
    "db_user": "qa_reader",
    "databases": ["app", "jobs"],
    "samples": [{"name": "Row counts", "sql": "SELECT count(*) FROM orders"}],
    "envs": {
        "qa": {"label": "QA", "endpoint": "db.qa.example.com"},
        "stg": {"enabled": False, "note": "No read-only user here yet."},
        "prod": {"endpoint": "db.example.com"},
    },
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    reset_config()
    p = projects.create("acme-portal", "Acme Portal")
    projects.activate(p.slug)
    yield p


@pytest.fixture
def configured(project):
    (project.folder / dbquery.CONFIG_FILE).write_text(json.dumps(CONFIG))
    return project


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "select count(*) from app.\"Orders\"",
    "SELECT 1;",
    "  SELECT 1 ;  ",
    "WITH t AS (SELECT 1 AS x) SELECT * FROM t",
    "EXPLAIN SELECT * FROM app.\"Customers\"",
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


# ── Project settings ─────────────────────────────────────────────────────────

def test_without_a_config_the_page_is_off(project):
    st = dbquery.status()
    assert st["configured"] is False and st["envs"] == []
    assert st["config_path"].endswith("projects/acme-portal/databases.json")
    assert not dbquery.configured() and dbquery.enabled_envs() == []
    with pytest.raises(dbquery.NotConfiguredError, match="No databases are set up"):
        dbquery.run_query("qa", "", "SELECT 1")


def test_config_lists_envs_and_never_allows_production(configured, monkeypatch):
    monkeypatch.setattr(dbquery, "probe_env", lambda cfg, env, timeout=8: (True, "ok"))
    assert dbquery.enabled_envs() == ["qa"]               # stg disabled, prod refused by name
    assert dbquery.databases() == ["app", "jobs"] and dbquery.default_database() == "app"
    st = dbquery.status()
    by_id = {e["id"]: e for e in st["envs"]}
    assert st["configured"] and st["auth"] == "password" and st["sso"] is None
    assert by_id["prod"]["enabled"] is False and "Production" in by_id["prod"]["note"]
    assert by_id["qa"]["reachable"] is True


def test_run_query_rejects_disabled_production_and_unknown_before_any_network(configured):
    for env, db in (("stg", "app"), ("prod", "app"), ("nope", "app"), ("qa", "not-a-db")):
        with pytest.raises(ValueError):
            dbquery.run_query(env, db, "SELECT 1")
    with pytest.raises(ValueError):
        dbquery.run_query("qa", "app", "DELETE FROM t")


def test_password_comes_from_the_secret_store_never_the_file(configured, monkeypatch):
    from oapw.project import secrets
    monkeypatch.setattr(dbquery, "_tool", lambda path, what: "/usr/bin/psql")
    monkeypatch.setattr(secrets, "get_secret", lambda service, key: "")
    with pytest.raises(dbquery.DbError, match="service oapw:db, key qa"):
        dbquery.run_query("qa", "", "SELECT 1")


@pytest.mark.parametrize("bad", [
    {"db_user": "", "databases": ["app"], "envs": {"qa": {"endpoint": "h"}}},
    {"db_user": "u", "databases": [], "envs": {"qa": {"endpoint": "h"}}},
    {"db_user": "u", "databases": ["app"], "envs": {}},
    {"db_user": "u", "databases": ["app"], "envs": {"qa": {}}},
    {"auth": "kerberos", "db_user": "u", "databases": ["app"], "envs": {"qa": {"endpoint": "h"}}},
    {"auth": "rds_iam", "db_user": "u", "databases": ["app"], "envs": {"qa": {"endpoint": "h"}}},
    {"db_user": "u", "databases": ["app"], "tunnel": {"host": "10.0.0.1"}, "envs": {"qa": {"endpoint": "h"}}},
])
def test_invalid_config_is_reported_not_used(project, bad):
    (project.folder / dbquery.CONFIG_FILE).write_text(json.dumps(bad))
    st = dbquery.status()
    assert st["configured"] is False and st["error"]
    assert not dbquery.configured()


# ── The MCP tool wraps the identical pipeline (agent-side data check) ───────

def test_mcp_db_query_tool_is_registered():
    from oapw import mcp_team
    fn, _desc, schema = mcp_team.TOOLS["db_query"]
    assert fn is mcp_team.db_query
    assert schema["required"] == ["env", "sql"]


async def test_mcp_db_query_rejects_writes_and_disabled_envs_via_the_same_guard(configured):
    from oapw import mcp_team
    from oapw.mcp_server import ToolError
    with pytest.raises(ToolError):
        await mcp_team.db_query("qa", "DELETE FROM app.\"Orders\"")
    with pytest.raises(ToolError):
        await mcp_team.db_query("qa", "SELECT 1; DROP TABLE t")
    with pytest.raises(ToolError):
        await mcp_team.db_query("stg", "SELECT 1")


async def test_mcp_db_query_returns_json_rows(monkeypatch):
    from oapw import mcp_team
    monkeypatch.setattr(dbquery, "run_query", lambda env, database, sql: {
        "columns": ["orders"], "rows": [["120"]], "rowCount": 1,
        "truncated": False, "elapsedMs": 3})
    out = json.loads(await mcp_team.db_query("qa", "SELECT count(*) FROM app.\"Orders\""))
    assert out["columns"] == ["orders"] and out["rows"] == [["120"]]


async def test_mcp_db_query_surfaces_sso_expiry_plainly(monkeypatch):
    from oapw import mcp_team
    from oapw.mcp_server import ToolError

    def expired(env, database, sql):
        raise dbquery.SsoExpiredError("Your AWS SSO session has expired. Re-login.")

    monkeypatch.setattr(dbquery, "run_query", expired)
    with pytest.raises(ToolError, match="SSO session has expired"):
        await mcp_team.db_query("qa", "SELECT 1")


def test_designer_offers_the_data_check_only_with_a_config(project):
    from oapw.team.agents import test_designer
    assert test_designer._db_check() is False
    (project.folder / dbquery.CONFIG_FILE).write_text(json.dumps(CONFIG))
    assert test_designer._db_check() is True
