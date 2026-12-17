"""Token use and cost of every cloud model call, and the budgets that stop a run before it costs too much.

One JSON line per call in .oapw/team/usage/YYYY-MM.jsonl:
    {"at", "task", "agent", "provider", "model", "intent", "input", "output", "cache_read", "cache_write", "usd"}

Prices are US dollars per million tokens. The defaults are Anthropic's list prices (they also apply to
Claude on Foundry); Bedrock, Azure OpenAI and GitHub Models bill their own rates, so set those on the
System page (settings "prices": {"<model>": [input, output]}).

Budgets fail closed: a cloud model with no known price is refused (its cost
cannot be bounded), an unreadable or invalid budget setting refuses calls
instead of silently defaulting, and parallel calls reserve their estimated
cost up front so a burst cannot overshoot the budget by more than one call.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import math
from typing import Any

from oapw.llm.base import BudgetReached, Usage

# model id fragment → (input, output, cache read, cache write) $ per million tokens
_PRICES: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    ("opus-5-5", (4.0, 20.0, 0.20, 5.0)),
    ("sonnet-5-5", (2.0, 10.0, 0.10, 2.5)),
    ("haiku-5-5", (0.10, 0.50, 0.01, 0.125)),
    ("opus-5", (5.0, 25.0, 0.50, 6.25)),
    ("sonnet-5", (2.0, 10.0, 0.20, 2.5)),
    ("opus-4", (5.0, 25.0, 0.50, 6.25)),
    ("sonnet-4", (3.0, 15.0, 0.30, 3.75)),
    ("haiku-4-5", (1.0, 5.0, 0.10, 1.25)),
)

DEFAULT_RUN_BUDGET = 5.0
DEFAULT_MONTH_BUDGET = 100.0


_TASK_CTX: contextvars.ContextVar[str] = contextvars.ContextVar("oapw_usage_task", default="")


def set_task_context(task_id: str) -> contextvars.Token:
    """Attribute legacy (non-TeamLLM) model calls to the running task."""
    return _TASK_CTX.set(task_id or "")


def reset_task_context(token: contextvars.Token) -> None:
    _TASK_CTX.reset(token)


def current_task() -> str:
    return _TASK_CTX.get()


def _settings() -> dict[str, Any]:
    from oapw.project import home
    path = home() / "settings.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        # A settings file that exists but cannot be read must not silently
        # reset budgets and prices to defaults: refuse cloud calls instead.
        raise BudgetReached(f"model settings are unreadable ({exc}); cloud calls are refused "
                            "until settings.json is fixed") from exc
    return data if isinstance(data, dict) else {}


def price(model: str) -> tuple[float, float, float, float] | None:
    own = (_settings().get("prices") or {}).get(model)
    if isinstance(own, list | tuple) and len(own) >= 2:
        try:
            i, o = float(own[0]), float(own[1])
            return (i, o, float(own[2]) if len(own) > 2 else i * 0.1, float(own[3]) if len(own) > 3 else i * 1.25)
        except (TypeError, ValueError):
            return None       # a malformed price is no price: the model is unpriced, calls are refused
    for frag, p in _PRICES:
        if frag in model:
            return p
    return None


def require_priced(model: str) -> tuple[float, float, float, float]:
    """The model's price, or refuse the call: unknown cost cannot be budgeted."""
    p = price(model)
    if p is None:
        raise BudgetReached(f"no price is known for model '{model}', so its cost cannot be budgeted; "
                            "set its price on the System page (settings \"prices\") or choose a priced model")
    return p


def estimate(model: str, prompt_chars: int, max_tokens: int | None = None, turns: int = 1) -> float:
    """Upper-bound-ish cost of one call, reserved before parallel calls start.

    Input is estimated from prompt length (plus system/schema overhead);
    output at a capped token count. Actuals are recorded after the call and
    the next call re-checks against them, so overshoot is bounded by one
    call's estimate error — never by the whole parallel burst.
    """
    p = require_priced(model)
    input_tokens = max(1, prompt_chars // 4) + 500
    output_tokens = min(max_tokens or 4096, 4096)
    turns = max(1, turns)
    return round(turns * (input_tokens * p[0] + output_tokens * p[1]) / 1_000_000, 6)


def cost(model: str, u: Usage) -> float:
    p = price(model)
    if p is None:
        return 0.0
    return (u.input * p[0] + u.output * p[1] + u.cache_read * p[2] + u.cache_write * p[3]) / 1_000_000


def _dir():
    from oapw.team.store import team_dir
    d = team_dir() / "usage"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _month_file(month: str | None = None):
    return _dir() / f"{month or dt.date.today().strftime('%Y-%m')}.jsonl"


def record(*, task: str, agent: str, provider: str, model: str, intent: str, usage: Usage) -> float:
    usd = round(cost(model, usage), 6)
    line = {"at": dt.datetime.now().isoformat(timespec="seconds"), "task": task or "-", "agent": agent,
            "provider": provider, "model": model, "intent": intent, **usage.as_dict(), "usd": usd}
    with _month_file().open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
    return usd


def _lines(month: str | None = None) -> list[dict[str, Any]]:
    path = _month_file(month)
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def totals(task: str | None = None, month: str | None = None) -> dict[str, Any]:
    """Calls, tokens and dollars this month (or for one task, across the last two months)."""
    rows = _lines(month)
    if task:
        last = (dt.date.today().replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
        rows = [r for r in _lines(last) + rows if r.get("task") == task]
    out: dict[str, Any] = {"calls": len(rows), "usd": 0.0, "input": 0, "output": 0, "cache_read": 0,
                           "cache_write": 0,
                           "unpriced": sorted({r["model"] for r in rows
                                               if r.get("provider") != "ollama" and price(r.get("model", "")) is None})}
    for r in rows:
        for k in ("input", "output", "cache_read", "cache_write"):
            out[k] += int(r.get(k, 0))
        out["usd"] += float(r.get("usd", 0.0))
    out["usd"] = round(out["usd"], 4)
    by_agent: dict[str, float] = {}
    for r in rows:
        by_agent[r.get("agent", "-")] = by_agent.get(r.get("agent", "-"), 0.0) + float(r.get("usd", 0.0))
    out["by_agent"] = {k: round(v, 4) for k, v in sorted(by_agent.items(), key=lambda kv: -kv[1])}
    return out


def _budget_value(settings: dict[str, Any], key: str, default: float) -> float:
    raw = settings.get(key)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise BudgetReached(f"model budget setting '{key}' is not a number ({raw!r}); "
                            "cloud calls are refused until it is fixed") from None
    if isinstance(raw, bool) or not math.isfinite(value) or value < 0:
        raise BudgetReached(f"model budget setting '{key}' is invalid ({raw!r}); "
                            "cloud calls are refused until it is fixed")
    return value


def budgets() -> dict[str, float]:
    s = _settings()
    return {"run": _budget_value(s, "run_budget_usd", DEFAULT_RUN_BUDGET),
            "month": _budget_value(s, "month_budget_usd", DEFAULT_MONTH_BUDGET)}


# Estimated cost of cloud calls currently in flight, per task. Reserved before a
# call starts and released when its actual cost is recorded, so parallel calls
# see each other's reservations instead of all passing one stale check.
_RESERVED: dict[str, float] = {}


def reserved(task: str = "") -> float:
    return _RESERVED.get(task or "-", 0.0)


def _reserved_total() -> float:
    return round(sum(_RESERVED.values()), 6)


def check(task: str, own_reserved: float = 0.0) -> None:
    """Raise BudgetReached when this run or this month has spent (or reserved) its budget.

    ``own_reserved`` excludes the caller's own in-flight reservation, so a call
    re-checking inside the semaphore does not refuse itself.
    """
    b = budgets()
    month = totals()["usd"] + _reserved_total() - own_reserved
    if month >= b["month"]:
        raise BudgetReached(f"monthly model budget reached (${month:.2f} of ${b['month']:.2f}); "
                            "raise it on the System page")
    if task:
        run = totals(task=task)["usd"] + reserved(task) - own_reserved
        if run >= b["run"]:
            raise BudgetReached(f"this run's model budget is used up (${run:.2f} of ${b['run']:.2f}); "
                                "raise it on the System page and run again")


def try_reserve(task: str, usd: float) -> float:
    """Reserve an estimated cost for an in-flight call. Returns the reserved amount.

    Admission is refused once spent + already-reserved reaches the budget, so
    a parallel burst can overshoot by at most the calls admitted before the
    budget filled — bounded, never unbounded.
    """
    check(task)
    key = task or "-"
    _RESERVED[key] = round(_RESERVED.get(key, 0.0) + usd, 6)
    return usd


def release(task: str, usd: float) -> None:
    key = task or "-"
    left = round(_RESERVED.get(key, 0.0) - usd, 6)
    if left > 0:
        _RESERVED[key] = left
    else:
        _RESERVED.pop(key, None)
