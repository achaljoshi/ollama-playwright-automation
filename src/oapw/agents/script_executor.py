"""ScriptExecutor — runs generated Playwright scripts, iterates on failure.

Each script is saved to .oapw/scripts/ so it can be inspected, re-run, and
promoted to tests/ as a permanent test file.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from oapw.core.config import get_config

if TYPE_CHECKING:
    from oapw.agents.script_planner import ScriptPlanner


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
    """Runs a Playwright script, captures output, and self-corrects on failure."""

    def __init__(self, planner: "ScriptPlanner | None" = None) -> None:
        self._planner = planner

    async def execute(
        self,
        script: str,
        goal: str,
        save_as: Path | None = None,
    ) -> ScriptResult:
        """Run *script*, fixing it up to max_iterations times if it fails."""
        cfg = get_config()
        max_iter = cfg.agent_script_max_iterations

        scripts_dir = cfg.data_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        slug = re.sub(r"[^a-zA-Z0-9]", "_", goal)[:50]
        script_path = save_as or (scripts_dir / f"{slug}_{int(time.time())}.py")
        script_path.write_text(script, encoding="utf-8")

        last_result: _RunResult | None = None
        for iteration in range(1, max_iter + 1):
            last_result = await self._run(script_path)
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
                    script=script_path.read_text(encoding="utf-8"),
                    goal=goal,
                    error=last_result.stderr + "\n" + last_result.stdout,
                )
                if fixed and fixed != script_path.read_text(encoding="utf-8"):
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
    async def _run(path: Path) -> "_RunResult":
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        proc = await asyncio.create_subprocess_exec(
            "python", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return _RunResult(exit_code=1, stdout="", stderr="Script timed out after 120s")
        return _RunResult(
            exit_code=proc.returncode or 0,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )


@dataclass
class _RunResult:
    exit_code: int
    stdout: str
    stderr: str


def _count_assertions(output: str) -> tuple[int, int]:
    passed = len(re.findall(r"^PASS:", output, re.MULTILINE))
    failed = len(re.findall(r"^FAIL:", output, re.MULTILINE))
    return passed, failed
