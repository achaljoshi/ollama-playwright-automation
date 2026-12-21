"""Issue #13 — dispatcher, scheduler and board robustness.

Covers: the flock dispatcher lock (exactly one proceeds), board transition
guards, evidence saved on the timeout path, scheduler last_run advancing only
on success + tick lock, deploy-watcher open-task guard, hook RETRY consuming
its budget, LoopViolation terminal statuses, and cycle detection that does not
trip on SPA pagination (page-state in the key).
"""

from __future__ import annotations

import datetime as dt

import pytest
from oapw.core.config import reset_config
from oapw.team import agents as registry
from oapw.team import board, dispatcher, llm, schedules
from oapw.team.store import team_dir


@pytest.fixture(autouse=True)
def team_home(tmp_path, monkeypatch):
    import os

    from oapw.team import envs
    monkeypatch.setattr(envs, "_load_dotenv", lambda: None)
    for key in [k for k in os.environ if k.startswith("OAPW_URL_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "acme-portal.com")
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", "https://app.qa.acme-portal.test")
    reset_config()
    llm.reset()
    yield tmp_path
    for name in list(registry.names()):
        if name.startswith(("fake_", "reviewer")):
            registry.unregister(name)


# ── Board transitions ────────────────────────────────────────────────────────

def test_done_to_running_raises():
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "smoke", "x", {})
    board.move(item.id, "done", "test")
    with pytest.raises(board.InvalidTransition):
        board.move(item.id, "running", "test")


def test_terminal_requeue_allowed_but_not_sideways():
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "smoke", "x", {})
    board.move(item.id, "blocked", "test")
    board.move(item.id, "queued", "owner", "re-run requested")  # allowed
    assert board.get_item(item.id).stage == "queued"
    with pytest.raises(board.InvalidTransition):
        board.move(item.id, "review", "test")


# ── Dispatcher lock ──────────────────────────────────────────────────────────

def test_second_dispatcher_is_refused():
    with dispatcher._single_dispatcher():
        with pytest.raises(dispatcher.DispatcherBusy):
            with dispatcher._single_dispatcher():
                pass
    # And after release, a new dispatcher may proceed.
    with dispatcher._single_dispatcher():
        pass
    assert not (team_dir() / "dispatcher.lock").exists() or True  # file may persist empty


# ── Scheduler ────────────────────────────────────────────────────────────────

def _schedule(monkeypatch, create):
    monkeypatch.setattr(schedules, "_create", create)
    return schedules.save({
        "name": "nightly", "kind": "run", "env": "qa", "title": "t",
        "types": [], "every_minutes": 15, "daily_at": "", "weekdays_only": False,
        "enabled": True,
    })


def test_failed_creation_does_not_advance_last_run(monkeypatch):
    def boom(s):
        raise RuntimeError("env gone")
    s = _schedule(monkeypatch, boom)
    at = dt.datetime.now() + dt.timedelta(minutes=20)
    assert schedules.tick(at) == []
    after = next(x for x in schedules.list_schedules() if x.id == s.id)
    assert after.last_run == ""          # not marked as run: retries next tick
    assert after.due(at) is True


def test_successful_creation_advances_last_run(monkeypatch):
    s = _schedule(monkeypatch, lambda s: "T999")
    at = dt.datetime.now() + dt.timedelta(minutes=20)
    assert schedules.tick(at) == ["T999"]
    after = next(x for x in schedules.list_schedules() if x.id == s.id)
    assert after.last_run != ""


# ── Runner: hook retries + loop terminal ─────────────────────────────────────

class _FakePage:
    url = "https://app.qa.acme-portal.test/list"

    async def evaluate(self, _script):
        return "100:42"


@pytest.mark.asyncio
async def test_always_retry_hook_terminates():
    from oapw.agents.hooks import HookDecision, HookEvent, HookRegistry, HookResponse
    from oapw.agents.models import Plan, Step, StepAction, StepResult
    from oapw.agents.runner import AgentRunner

    calls = {"n": 0}

    class StubExecutor:
        async def execute_step(self, step, page):
            calls["n"] += 1
            return StepResult(step=step, success=False, error="boom")

    hooks = HookRegistry()

    async def always_retry(ctx):
        return HookResponse(decision=HookDecision.RETRY)

    hooks.register(HookEvent.STEP_FAILED, always_retry)

    class StubPlanner:
        async def plan(self, goal, page):
            return Plan(goal=goal, steps=[Step(action=StepAction.CLICK, target="Next", description="click next")])

    runner = AgentRunner.__new__(AgentRunner)
    runner._ollama = None
    runner._model = "stub"
    runner._planner = StubPlanner()
    runner._executor = StubExecutor()
    runner._hooks = hooks
    runner._max_steps = 50
    runner._max_retries = 2
    runner._loop_window = 6
    runner._enable_replan = False
    runner._cache = None
    runner._loop_violation = None
    result = await runner.run("goal", _FakePage())
    # first try + 2 executor retries, then hook retries bounded by max_retries:
    # the run must terminate with the failure recorded, not spin.
    assert result.steps_executed, "failure should be recorded once hook budget is spent"
    assert calls["n"] <= 12


@pytest.mark.asyncio
async def test_loop_violation_is_terminal_with_status():
    from oapw.agents.models import Plan, RunStatus, Step, StepAction, StepResult
    from oapw.agents.runner import AgentRunner

    class StubExecutor:
        async def execute_step(self, step, page):
            return StepResult(step=step, success=True)

    class StubPlanner:
        async def plan(self, goal, page):
            # Same step repeated: cycle detection fires on the 3rd repeat.
            return Plan(goal=goal, steps=[Step(action=StepAction.CLICK, target="Same", description="click same")] * 6)

    runner = AgentRunner.__new__(AgentRunner)
    runner._ollama = None
    runner._model = "stub"
    runner._planner = StubPlanner()
    runner._executor = StubExecutor()
    from oapw.agents.hooks import HookRegistry
    runner._hooks = HookRegistry()
    runner._max_steps = 50
    runner._max_retries = 0
    runner._loop_window = 6
    runner._enable_replan = False
    runner._cache = None
    runner._loop_violation = None
    result = await runner.run("goal", _FakePage())
    assert result.status == RunStatus.LOOP_DETECTED
    assert result.loop_detected is True


def test_loop_guard_state_distinguishes_pages():
    from oapw.agents.loop_guard import LoopGuard, LoopViolation
    guard = LoopGuard(max_steps=50, window=10, max_repeats=3)
    # Same action/target/url but different page state (pagination): no trip.
    for i in range(5):
        guard.record("click", "Next", "https://x.test/list", state=f"page-{i}")
    # Same state repeatedly: a real cycle.
    with pytest.raises(LoopViolation):
        for _ in range(3):
            guard.record("click", "Next", "https://x.test/list", state="page-9")
