"""ScriptExecutor — runs generated Playwright scripts, iterates on failure.

Generated scripts are untrusted code: they run only after static checks (no filesystem, process
or network escapes), only with explicit approval for that exact script (each model repair is new
code and needs approval again), and only inside the sandbox (scrubbed environment, confined
working directory, limits and a hard timeout). Without approval nothing runs.

Each script is saved to .oapw/scripts/ so it can be inspected, re-run, and
promoted to tests/ as a permanent test file.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from oapw.core.config import get_config
from oapw.core.sandbox import check_python_script, code_hash, run_confined, scrubbed_env

if TYPE_CHECKING:
    from oapw.agents.script_planner import ScriptPlanner

# (content hash, script) -> approved?  The CLI asks the owner; tests may pre-approve.
Approver = Callable[[str, str], bool]


@dataclass
class ScriptResult:
    passed: bool
    script_path: Path
    output: str = ""
    error: str = ""
    iterations: int = 1
    assertions_passed: int = 0
    assertions_failed: int = 0


class ScriptExecutor:
    """Runs a Playwright script in the sandbox, captures output, and self-corrects on failure."""

    def __init__(self, planner: ScriptPlanner | None = None) -> None:
        self._planner = planner

    async def execute(
        self,
        script: str,
        goal: str,
        save_as: Path | None = None,
        approver: Approver | None = None,
        allowed_hosts: set[str] | None = None,
    ) -> ScriptResult:
        """Run *script* if it passes static checks and *approver* approves it; fix and retry on failure."""
        cfg = get_config()
        max_iter = cfg.agent_script_max_iterations

        scripts_dir = cfg.data_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        slug = re.sub(r"[^a-zA-Z0-9]", "_", goal)[:50]
        script_path = save_as or (scripts_dir / f"{slug}_{int(time.time())}.py")
        script_path.write_text(script, encoding="utf-8")

        last_result: _RunResult | None = None
        for iteration in range(1, max_iter + 1):
            current = script_path.read_text(encoding="utf-8")
            problems = check_python_script(current, allowed_hosts)
            if problems:
                return ScriptResult(
                    passed=False, script_path=script_path, iterations=iteration,
                    error="static checks rejected the generated script: " + "; ".join(problems))
            digest = code_hash(current)
            if approver is None or not approver(digest, current):
                return ScriptResult(
                    passed=False, script_path=script_path, iterations=iteration,
                    error="the generated script was not approved, so it was not run")
            last_result = await self._run(script_path, scripts_dir, slug)
            if last_result.exit_code == 0:
                passed, failed = _count_assertions(last_result.stdout)
                return ScriptResult(
                    passed=True,
                    script_path=script_path,
                    output=last_result.stdout,
                    iterations=iteration,
                    assertions_passed=passed,
                    assertions_failed=failed,
                )
            if iteration < max_iter and self._planner is not None:
                fixed = await self._planner.fix(
                    script=current,
                    goal=goal,
                    error=last_result.stderr + "\n" + last_result.stdout,
                )
                if fixed and fixed != current:
                    script_path.write_text(fixed, encoding="utf-8")
                else:
                    break  # LLM couldn't improve it

        passed, failed = _count_assertions(last_result.stdout if last_result else "")
        return ScriptResult(
            passed=False,
            script_path=script_path,
            output=last_result.stdout if last_result else "",
            error=last_result.stderr if last_result else "no output",
            iterations=max_iter,
            assertions_passed=passed,
            assertions_failed=failed,
        )

    @staticmethod
    async def _run(path: Path, scripts_dir: Path, slug: str) -> _RunResult:
        sandbox_dir = scripts_dir / f"sandbox-{slug}"
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        run_copy = sandbox_dir / "script.py"
        run_copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        env = scrubbed_env({}, sandbox_dir)
        readable = [Path(sys.prefix)]        # the interpreter and its packages, nothing else of ours
        code, out = await asyncio.to_thread(
            run_confined, [sys.executable, str(run_copy)], sandbox_dir, env, 120, 200_000,
            [sandbox_dir], readable)
        if code == 124:
            return _RunResult(exit_code=1, stdout=out, stderr="Script timed out after 120s")
        return _RunResult(exit_code=code, stdout=out if code == 0 else "", stderr="" if code == 0 else out)


@dataclass
class _RunResult:
    exit_code: int
    stdout: str
    stderr: str


def _count_assertions(output: str) -> tuple[int, int]:
    passed = len(re.findall(r"^PASS:", output, re.MULTILINE))
    failed = len(re.findall(r"^FAIL:", output, re.MULTILINE))
    return passed, failed
