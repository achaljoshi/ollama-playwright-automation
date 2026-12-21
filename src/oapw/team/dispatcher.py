"""Dispatcher — plain code, no model, keeps work moving.

One pass (``dispatch_once``):
  1. STOP set → do nothing, say so.
  2. Apply answered cards (KB upserts, Jira filing … from the registered appliers).
  3. Resume items whose card was answered; recover items left 'running' by a crashed process.
  4. Find runnable items: queued, every dependency finished. A dependency that failed or was blocked
     blocks its dependents with the reason (a failed Smoke check holds the env: env issue, not bugs).
  5. Run them, at most ``max_parallel`` at once, each inside its budget, with a fresh context, a
     fresh browser context carrying the policy, and the owner's undelivered answers.
     Model batching: items for the judge model run only when no default-model item is runnable, so
     the 7b model is loaded once per batch instead of once per item.
  6. Every result goes through the evidence gate; reviewable results go to the Evidence Reviewer.
Only one dispatcher may run at a time (lock file with the pid).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from oapw.llm.base import BudgetReached, ModelUnavailable, Refused
from oapw.team import agents as registry
from oapw.team import approvals, board, gates, ledger
from oapw.team.agents.base import AgentContext, AgentResult
from oapw.team.board import TERMINAL, WorkItem
from oapw.team.config import DEFAULT, agent_config, resolve_model, team_config
from oapw.team.envs import EnvError, load_env
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import TeamLLM
from oapw.team.policy import Policy, PolicyViolation
from oapw.team.store import stop_file, team_dir

if TYPE_CHECKING:
    from oapw.core.browser import BrowserManager

ACTOR = "dispatcher"
REVIEWER = "reviewer"


@dataclass
class DispatchReport:
    stopped: bool = False
    ran: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)
    applied: list[tuple[str, str]] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


class DispatcherBusy(RuntimeError):
    pass


@contextmanager
def _single_dispatcher():
    """Exactly one dispatcher at a time (issue #13).

    The old check-then-write pid file let two dispatchers start together, and
    its cleanup unlinked whoever's lock was there. Now the lock is an OS flock
    held for the whole pass: a second dispatcher fails fast, a crashed one
    releases automatically, and we only ever remove our own lock file.
    """
    lock = team_dir() / "dispatcher.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DispatcherBusy("another dispatcher is running") from exc
        except ImportError:  # non-POSIX fallback: pid liveness check
            try:
                pid = int(os.read(fd, 32).decode().strip() or 0)
            except ValueError:
                pid = 0
            alive = False
            if pid and pid != os.getpid():
                try:
                    os.kill(pid, 0)
                    alive = True
                except PermissionError:
                    alive = True  # exists, owned by someone else
                except ProcessLookupError:
                    alive = False
            if alive:
                raise DispatcherBusy(f"another dispatcher is running (pid {pid})") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except ImportError:
            pass
        os.close(fd)
        # Unlink only if the file still names us (a successor may hold it).
        try:
            if lock.read_text().strip() == str(os.getpid()):
                lock.unlink(missing_ok=True)
        except OSError:
            pass


def _rag():
    try:
        from oapw.knowledge.rag import get_rag_retriever
        return get_rag_retriever()
    except Exception:
        return None


# ── Readiness ─────────────────────────────────────────────────────────────────

def _dependency_state(item: WorkItem) -> tuple[str, str]:
    """('ready' | 'wait' | 'blocked', reason). Items with spec "always" only wait: they report on failures."""
    for dep_id in item.depends_on:
        dep = board.get_item(dep_id)
        if dep is None:
            return "blocked", f"dependency {dep_id} does not exist"
        if dep.stage not in TERMINAL:
            return "wait", ""
        if item.spec.get("always"):
            continue
        if dep.stage in ("failed", "blocked"):
            return "blocked", f"dependency {dep.id} ({dep.agent_type}) ended {dep.stage}: {dep.reason}"
        if dep.verdict == "failed":
            kind = "environment issue" if dep.agent_type == "smoke" else "dependency failed"
            return "blocked", f"{kind}: {dep.id} ({dep.agent_type}) failed — {dep.reason or dep.result.get('summary', '')}"
    return "ready", ""


def _resume_answered(report: DispatchReport) -> None:
    for item in board.list_items(stage="needs_answer"):
        card_id = item.result.get("needs_answer", "")
        card = approvals.get(card_id) if card_id else None
        if card is None or card.status != "open":
            board.move(item.id, "queued", ACTOR, f"owner answered {card_id}", attempts=max(0, item.attempts - 1))
            report.resumed.append(item.id)


def _recover_stale() -> None:
    now = dt.datetime.now()
    for item in board.list_items(stage="running"):
        try:
            started = dt.datetime.fromisoformat(item.started_at)
        except ValueError:
            continue
        if item.spec.get("external"):
            # Driven from Claude Code: never re-run by the app's own agent; give up after 4 hours.
            if (now - started).total_seconds() > 4 * 3600:
                board.move(item.id, "blocked", ACTOR, f"the {item.spec['external']} session never finished")
            continue
        if (now - started).total_seconds() > 2 * agent_config(item.agent_type).budget_s:
            board.move(item.id, "queued", ACTOR, "recovered: left running by a stopped dispatcher")


def _runnable(report: DispatchReport) -> list[WorkItem]:
    ready: list[WorkItem] = []
    for item in board.list_items(stage="queued"):
        if registry.get(item.agent_type) is None:
            board.move(item.id, "blocked", ACTOR, f"no agent registered for type '{item.agent_type}'")
            report.blocked.append(item.id)
            continue
        state, reason = _dependency_state(item)
        if state == "blocked":
            board.move(item.id, "blocked", ACTOR, reason)
            report.blocked.append(item.id)
        elif state == "ready":
            ready.append(item)
    return _same_model_first(ready)


def _same_model_first(ready: list[WorkItem]) -> list[WorkItem]:
    """Of the ready items, those whose first model call needs the model already in memory (nothing
    loaded yet: the small fast model first). Switching models costs a reload and, on small machines,
    memory the browser needs."""
    from oapw.core import model_router, ollama_client
    from oapw.llm import registry
    if not ready or not registry.is_local():   # cloud models are not loaded into this machine's memory
        return ready
    loaded = model_router.tier_of_model(ollama_client._LAST_MODEL) or "fast"

    def tier(item: WorkItem) -> str:
        pinned = agent_config(item.agent_type).model
        return model_router.first_tier(item.agent_type, resolve_model(pinned) if pinned not in ("", DEFAULT) else "")
    same = [i for i in ready if tier(i) == loaded]
    return same or ready


# ── Running one item ──────────────────────────────────────────────────────────

async def _run_item(item: WorkItem, browser: BrowserManager | None, report: DispatchReport) -> None:
    if not board.claim(item.id, ACTOR):
        return
    # Prelude inside the guarded region (issue #13): a poisoned item (deleted
    # task, unregistered agent) must end blocked, not tear down its siblings.
    try:
        item = board.get_item(item.id)  # type: ignore[assignment]
        task = board.get_task(item.task_id)
        if task is None:
            board.move(item.id, "blocked", ACTOR, f"task {item.task_id} no longer exists")
            return
        cfg = agent_config(item.agent_type)
        agent_cls = registry.get(item.agent_type)
        if agent_cls is None:
            board.move(item.id, "blocked", ACTOR, f"no agent registered for type '{item.agent_type}'")
            return
    except Exception as exc:
        ledger.log(item.agent_type, "error", f"{item.id}: prelude: {type(exc).__name__}: {exc}", item.task_id)
        try:
            board.move(item.id, "blocked", ACTOR, f"could not start: {type(exc).__name__}: {exc}")
        except Exception:
            pass
        return
    report.ran.append(item.id)

    try:
        env = load_env(task.env)
    except EnvError as exc:
        board.move(item.id, "blocked", ACTOR, str(exc))
        return

    policy = Policy(env=env, agent=item.agent_type, task_id=task.id,
                    may_write=cfg.writes, allow_write_paths=cfg.allow_write_paths)
    evidence = EvidenceBundle(item.id, item.attempts, env.name, item.agent_type)
    answers = approvals.pending_for(item.agent_type, task.id)
    for card in answers:
        approvals.mark_delivered(card.id)
    ctx = AgentContext(task=task, item=item, env=env, policy=policy, evidence=evidence,
                       llm=TeamLLM(item.agent_type, cfg.model, task_id=task.id), config=cfg, rag=_rag(), answers=answers)

    agent = agent_cls()
    from oapw.llm import usage as _usage
    _task_token = _usage.set_task_context(task.id)
    try:
        async with AsyncExitStack() as stack:
            if agent_cls.needs_browser:
                if browser is None:
                    raise RuntimeError("this agent needs a browser but none was started")
                from oapw.team import recordings
                context = await stack.enter_async_context(
                    browser.new_context(**recordings.context_options(evidence.dir)))
                tracing = await recordings.start(context)
                stack.push_async_callback(recordings.stop, context, evidence.dir, tracing)  # before the context closes
                await policy.install(context)
                page = await context.new_page()
                page.on("console", lambda m: evidence.console(f"console.{m.type}: {m.text}")
                        if m.type in ("error", "warning") else None)
                page.on("requestfailed", lambda r: evidence.console(f"request failed: {r.method} {r.url}"))
                ctx.browser_context, ctx.page = context, page
            result: AgentResult = await asyncio.wait_for(agent.run(ctx), timeout=cfg.budget_s)
    except TimeoutError:
        # The timed-out attempt is the one most needing debugging: keep its
        # evidence and point the board at it (issue #13).
        evidence.blocked_requests = policy.blocked
        evidence.save()
        _retry_or_end(item, cfg.max_attempts, "blocked", f"budget of {cfg.budget_s}s exceeded",
                      evidence_dir=str(evidence.dir))
        return
    except asyncio.CancelledError:
        # STOP arrived mid-item: keep the evidence, end the item, propagate.
        evidence.blocked_requests = policy.blocked
        evidence.save()
        board.move(item.id, "blocked", ACTOR, "stopped by owner (STOP set)",
                   evidence_dir=str(evidence.dir))
        raise
    except PolicyViolation as exc:
        evidence.blocked_requests = policy.blocked
        evidence.save()
        board.move(item.id, "blocked", ACTOR, f"policy: {exc}", evidence_dir=str(evidence.dir))
        return
    except BudgetReached as exc:   # no retry: the budget has to be raised first
        evidence.save()
        ledger.log(item.agent_type, "budget", f"{item.id}: {exc}", task.id)
        board.move(item.id, "blocked", ACTOR, f"model budget: {exc}", evidence_dir=str(evidence.dir))
        return
    except ModelUnavailable as exc:   # no retry: the model has to become reachable first
        evidence.save()
        ledger.log(item.agent_type, "model-unavailable", f"{item.id}: {exc}", task.id)
        board.move(item.id, "blocked", ACTOR, f"model unavailable: {exc}", evidence_dir=str(evidence.dir))
        return
    except Refused as exc:         # the model declined: a person has to look, retrying will not help
        evidence.save()
        ledger.log(item.agent_type, "model-refused", f"{item.id}: {exc}", task.id)
        board.move(item.id, "done", ACTOR, f"not verified: {exc}", verdict="unverified",
                   evidence_dir=str(evidence.dir))
        return
    except Exception as exc:  # agent defect or unexpected page state
        ledger.log(item.agent_type, "error", f"{item.id}: {type(exc).__name__}: {exc}", task.id)
        evidence.blocked_requests = policy.blocked
        evidence.save()
        _retry_or_end(item, cfg.max_attempts, "failed", f"{type(exc).__name__}: {exc}",
                      evidence_dir=str(evidence.dir))
        return
    finally:
        _usage.reset_task_context(_task_token)

    evidence.blocked_requests = policy.blocked
    evidence.save()
    for card in answers:
        approvals.ack(card.id, f"used by {item.id}: {result.summary[:200]}")
    _add_follow_ups(task.id, result)
    if isinstance(result.data.get("task_plan"), dict):
        board.update_task(task.id, plan=result.data["task_plan"])

    payload: dict[str, Any] = {"summary": result.summary, "data": result.data, "kb_used": ctx.kb_used}
    if result.needs_answer:
        payload["needs_answer"] = result.needs_answer
        board.move(item.id, "needs_answer", ACTOR, f"waiting for the owner on {result.needs_answer}",
                   result=payload, evidence_dir=str(evidence.dir))
        return

    _finish(item, agent_cls.reviewable, result, payload, str(evidence.dir), task.env)


def _save_record(task_id: str) -> None:
    """Rewrite the run's test record (designed cases, results, evidence) after every step."""
    from oapw.team import report as reports
    try:
        reports.save_test_record(task_id)
    except Exception as exc:  # a record that cannot be written must not stop the run
        ledger.log(ACTOR, "error", f"test record for {task_id}: {type(exc).__name__}: {exc}", task_id)


def _add_follow_ups(task_id: str, result: AgentResult) -> list[str]:
    """Create follow-up items in order. "@N" in depends_on or a spec value means follow-up N's id."""
    created: list[str] = []

    def resolve(value: Any) -> Any:
        if isinstance(value, str) and value.startswith("@") and value[1:].isdigit():
            idx = int(value[1:])
            return created[idx] if idx < len(created) else value
        if isinstance(value, list):
            return [resolve(v) for v in value]
        if isinstance(value, dict):
            return {k: resolve(v) for k, v in value.items()}
        return value

    for fu in result.follow_ups:
        item = board.add_item(task_id, fu.agent_type, fu.title, resolve(fu.spec), resolve(fu.depends_on))
        created.append(item.id)
    return created


TESTING_AGENTS = ("functional", "api", "exploratory", "accessibility", "performance", "visual", "security",
                  "cross_browser", "access", "data_access", "contract", "responsive", "email_check", "localization", "load")


def _queue_server_logs(item: WorkItem) -> None:
    """A failed test on an environment with a log source: read what the server logged meanwhile."""
    if item.verdict != "failed" or item.agent_type not in TESTING_AGENTS or registry.get("server_logs") is None:
        return
    from oapw.project import current
    task = board.get_task(item.task_id)
    project = current()
    env = project.environments.get(task.env) if project and task else None
    if env is None or not env.logs.type:
        return
    if any(i.agent_type == "server_logs" and i.spec.get("target") == item.id for i in board.list_items(item.task_id)):
        return
    board.add_item(item.task_id, "server_logs", f"Server logs for {item.id}", {"target": item.id})


_FINAL_SEEN: set[tuple[str, str]] = set()


def _on_final(item_id: str) -> None:
    """A testing item has its final verdict: keep the regression suite's record, re-run a suite failure once."""
    from oapw.team import recordings, suite
    item = board.get_item(item_id)
    if item is None:
        return
    # Idempotency (issue #13): the same finished attempt must not record suite
    # stats or spawn a flake re-run twice if a caller retries this hook.
    key = (item.id, item.finished_at)
    if key in _FINAL_SEEN:
        return
    _FINAL_SEEN.add(key)
    recordings.prune(item.evidence_dir, item.verdict)
    _queue_server_logs(item)
    if not item.spec.get("suite_id"):
        return
    sid = item.spec["suite_id"]
    if item.spec.get("rerun"):
        original = item.spec.get("rerun_of", "")
        if item.verdict == "passed":
            suite.record(sid, "passed", flaky=True)
            if original:
                board.move(original, "done", ACTOR, f"flaky: failed, then passed on re-run {item.id}", verdict="unverified")
        else:
            suite.record(sid, item.verdict or "failed")
        return
    if item.verdict == "failed":
        rerun = board.add_item(item.task_id, item.agent_type, f"{item.title} (re-run)",
                               {**item.spec, "rerun": True, "rerun_of": item.id})
        board.event(ACTOR, "flake-check", f"{item.id} failed: re-running once as {rerun.id}", item.task_id, item.id)
    else:
        suite.record(sid, item.verdict or "unverified")


def _post_task_items() -> None:
    """Once a task's testing has finished: remove its test data, then queue the Curator (once each)."""
    for task in board.list_tasks():
        items = board.list_items(task.id)
        setup = next((i for i in items if i.agent_type == "test_data" and i.spec.get("phase") == "setup"), None)
        if setup and setup.stage == "done" and not any(i.agent_type == "test_data" and i.spec.get("phase") == "teardown"
                                                       for i in items):
            if all(i.stage in TERMINAL for i in items):
                board.add_item(task.id, "test_data", "Remove test data", {**setup.spec, "phase": "teardown"})
            continue
        if not any(i.agent_type in TESTING_AGENTS for i in items):
            continue
        if any(i.stage not in TERMINAL for i in items):
            continue
        if not any(i.agent_type == "curator" for i in items):
            if registry.get("curator") is not None:
                board.add_item(task.id, "curator", "Curate results: knowledge, bugs, suite", {})
            continue
        _after_curator(task, items)


def _after_curator(task: board.Task, items: list[WorkItem]) -> None:
    """Once the Curator is done: automate the passing cases (if asked) and offer test-management publishing."""
    from oapw.project import current
    project = current()
    if task.plan.get("automate_after") and not any(i.agent_type == "automation" for i in items) \
            and registry.get("automation") is not None:
        for it in items:
            if it.agent_type in ("functional", "api") and it.verdict == "passed" and it.spec.get("case") \
                    and not it.spec.get("rerun"):
                board.add_item(task.id, "automation", f"Automate: {it.title}"[:200],
                               {"case": it.spec["case"], "source_item": it.id})
    tm = project.test_management if project else None
    if tm and tm.type and registry.get("tms_sync") is not None and not any(i.agent_type == "tms_sync" for i in items) \
            and any(i.agent_type in ("functional", "api") and i.spec.get("case") for i in items):
        board.add_item(task.id, "tms_sync", "Publish results to test management", {})


def _retry_or_end(item: WorkItem, max_attempts: int, end_stage: str, reason: str,
                  evidence_dir: str = "") -> None:
    fields: dict[str, Any] = {"evidence_dir": evidence_dir} if evidence_dir else {}
    if item.attempts < max_attempts:
        board.move(item.id, "queued", ACTOR, f"retry after: {reason}", **fields)
    else:
        board.move(item.id, end_stage, ACTOR, reason, **fields)
        if item.agent_type == REVIEWER and item.spec.get("target"):
            board.move(item.spec["target"], "done", ACTOR, f"review could not run: {reason}", verdict="unverified")
            _on_final(item.spec["target"])


def _finish(item: WorkItem, reviewable: bool, result: AgentResult, payload: dict[str, Any],
            evidence_dir: str, env: str) -> None:
    from pathlib import Path

    gate = gates.check(Path(evidence_dir), env)
    if not gate.ok:
        cfg = agent_config(item.agent_type)
        board.move(item.id, "queued" if item.attempts < cfg.max_attempts else "blocked", ACTOR,
                   f"evidence gate: {gate.reason}", result=payload, evidence_dir=evidence_dir)
        return
    for warning in gate.warnings:
        ledger.log(ACTOR, "evidence-gate", f"{item.id}: {warning}", item.task_id)

    # Verdict reconciliation: the claimed verdict must be earned by the criteria.
    # A claimed pass with no passed criterion is a gate failure; any other
    # mismatch is overridden with the recomputed verdict and logged, so no
    # agent (reviewable or not) can declare a result its evidence contradicts.
    verdict = result.verdict
    if verdict == "passed" and gate.overall != "passed":
        data = EvidenceBundle.load(Path(evidence_dir))
        if not any(c.get("verdict") == "passed" for c in data.get("criteria") or []):
            cfg = agent_config(item.agent_type)
            board.move(item.id, "queued" if item.attempts < cfg.max_attempts else "blocked", ACTOR,
                       f"verdict mismatch: claimed passed but the evidence shows {gate.overall} "
                       "with no passed criterion", result=payload, evidence_dir=evidence_dir)
            return
        ledger.log(ACTOR, "verdict-mismatch",
                   f"{item.id}: claimed passed, evidence shows {gate.overall}; using the evidence verdict",
                   item.task_id)
        verdict = gate.overall
    elif verdict == "failed" and gate.overall == "passed":
        ledger.log(ACTOR, "verdict-mismatch",
                   f"{item.id}: claimed failed, evidence shows passed; using the evidence verdict",
                   item.task_id)
        verdict = "passed"

    if item.agent_type == REVIEWER:
        target = item.spec.get("target", "")
        board.move(item.id, "done", ACTOR, result.summary, verdict=verdict,
                   result=payload, evidence_dir=evidence_dir)
        if target:
            # Stale-review guard (issue #13): if the target was re-run while
            # this review was pending, its evidence_dir/stage no longer match
            # what was reviewed — the verdict must not overwrite the newer
            # run. The re-run queues a fresh review of its own.
            current = board.get_item(target)
            reviewed_dir = item.spec.get("evidence_dir", "")
            if current is None or current.stage != "review" or (
                    reviewed_dir and current.evidence_dir != reviewed_dir):
                ledger.log(ACTOR, "stale-review",
                           f"{item.id}: target {target} moved on; verdict not applied", item.task_id)
                return
            board.move(target, "done", ACTOR, f"reviewed by {item.id}: {result.summary}", verdict=verdict)
            _on_final(target)
        return

    if reviewable and registry.get(REVIEWER) is not None:
        board.move(item.id, "review", ACTOR, "evidence gate passed", verdict=verdict,
                   result=payload, evidence_dir=evidence_dir)
        board.add_item(item.task_id, REVIEWER, f"Review {item.id}: {item.title}",
                       {"target": item.id, "evidence_dir": evidence_dir, "claimed_verdict": verdict})
        return

    board.move(item.id, "done", ACTOR, result.summary, verdict=verdict,
               result=payload, evidence_dir=evidence_dir)
    _on_final(item.id)


# ── Passes ────────────────────────────────────────────────────────────────────

async def dispatch_once(drain: bool = True, headless: bool = True) -> DispatchReport:
    """Run one pass. With ``drain`` it keeps going until nothing is runnable (deps unlock mid-pass)."""
    report = DispatchReport()
    if stop_file().exists():
        report.stopped = True
        report.messages.append(f"STOP is set: {stop_file().read_text(encoding='utf-8').strip()}")
        return report

    registry.load_builtin()
    from oapw.team import appliers
    appliers.register_all()
    with _single_dispatcher():
        report.applied = approvals.apply_answered()
        _resume_answered(report)
        _recover_stale()

        limit = asyncio.Semaphore(max(1, team_config().max_parallel))
        async with AsyncExitStack() as stack:
            browser = None
            while not stop_file().exists():
                _post_task_items()
                batch = _runnable(report)
                if not batch:
                    break
                if browser is None and any(registry.get(i.agent_type).needs_browser for i in batch):  # type: ignore[union-attr]
                    from oapw.core.browser import managed_browser
                    browser = await stack.enter_async_context(managed_browser(headless=headless))

                async def _guarded(it: WorkItem, browser: BrowserManager | None = browser) -> None:
                    async with limit:
                        await _run_item(it, browser, report)
                    _save_record(it.task_id)

                # STOP must interrupt in-flight work in seconds, not at the
                # next batch boundary (issue #13): race the batch against a
                # stop watcher and cancel what is still running.
                tasks = [asyncio.ensure_future(_guarded(i)) for i in batch]

                async def _stop_watcher() -> None:
                    while not stop_file().exists():
                        await asyncio.sleep(0.5)

                watcher = asyncio.ensure_future(_stop_watcher())
                try:
                    done, pending = await asyncio.wait(
                        [*tasks, watcher], return_when=asyncio.FIRST_COMPLETED)
                    if watcher in done:
                        for t in tasks:
                            t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                    else:
                        watcher.cancel()
                        # One poisoned item must not tear down its siblings.
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                        for it, res in zip(batch, results, strict=True):
                            if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                                ledger.log(ACTOR, "error",
                                           f"{it.id}: dispatcher: {type(res).__name__}: {res}", it.task_id)
                finally:
                    watcher.cancel()
                if not drain:
                    break

        for task in board.list_tasks():
            if task.status in ("open", "needs_answer"):
                board.rollup_task(task.id)
    if report.ran and drain:
        await _free_models()
    return report


async def _free_models() -> None:
    """Nothing left to run: give the memory back (memory saver), instead of waiting for keep-alive."""
    from oapw.core import model_router, ollama_client
    from oapw.llm import registry
    if not registry.is_local() or not model_router.memory_saver():
        return
    try:
        gone = await ollama_client.get_ollama_client().unload_chat_models()
        ollama_client._LAST_MODEL = None
        if gone:
            ledger.log(ACTOR, "models-unloaded", f"queue empty: unloaded {', '.join(gone)}")
    except Exception:  # Ollama stopped meanwhile: nothing to free
        pass


async def dispatch_loop(interval_s: int = 30, headless: bool = True, on_pass=None) -> None:
    """Keep dispatching until STOP is set. Cheap when idle: no model is called without work."""
    while not stop_file().exists():
        report = await dispatch_once(drain=True, headless=headless)
        if on_pass:
            on_pass(report)
        await asyncio.sleep(interval_s)


def stop(reason: str) -> None:
    stop_file().write_text(reason or "stopped", encoding="utf-8")
    ledger.log("owner", "STOP", reason)


def resume() -> None:
    stop_file().unlink(missing_ok=True)
    ledger.log("owner", "RESUME", "")
