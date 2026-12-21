"""Issue #17 — the CLI is the primary entry point: it gets tests.

CliRunner smoke coverage for every command group (deleting a command
decorator fails here), plus the commands that are safe to run in a sandbox:
version, init, cache stats/clear, and kb eval's exit codes.
"""

from __future__ import annotations

import pytest
from oapw.cli.main import app
from oapw.core.config import reset_config
from typer.testing import CliRunner

runner = CliRunner()


@pytest.fixture(autouse=True)
def cli_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    reset_config()
    yield tmp_path
    reset_config()


@pytest.mark.parametrize("args", [
    [], ["cache"], ["kb"], ["auth"], ["generate"], ["run"],
    ["team"], ["project"], ["web"],
])
def test_help_smoke_per_group(args):
    result = runner.invoke(app, [*args, "--help"])
    assert result.exit_code == 0, result.output


def test_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "QA Agent Team" in result.output


def test_version_flag():
    # docs/cli-reference.md documents --version; it must exist (issue #28)
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip()


def test_unknown_option_exits_2():
    result = runner.invoke(app, ["--no-such-option"])
    assert result.exit_code == 2


def test_init_creates_project_skeleton(tmp_path):
    target = tmp_path / "proj"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.output
    assert (target / "conftest.py").exists()
    assert (target / ".env.example").exists()
    assert (target / "tests" / "test_example.py").exists()
    # Second run without --force skips existing files but still succeeds.
    again = runner.invoke(app, ["init", str(target)])
    assert again.exit_code == 0
    assert "skipped" in again.output


def test_cache_stats_and_clear():
    stats = runner.invoke(app, ["cache", "stats"])
    assert stats.exit_code == 0, stats.output
    cleared = runner.invoke(app, ["cache", "clear", "--yes"])
    assert cleared.exit_code == 0, cleared.output
    assert "Cache cleared" in cleared.output


def test_kb_eval_without_project_exits_1():
    result = runner.invoke(app, ["kb", "eval", "--min", "recall=0.8"])
    assert result.exit_code == 1
    assert "No active project" in result.output


def test_kb_stats_without_project_is_graceful():
    result = runner.invoke(app, ["kb", "stats"])
    assert result.exit_code in (0, 1)
