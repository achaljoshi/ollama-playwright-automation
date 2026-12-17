"""Token use and cost of every cloud model call, and the budgets that stop a run before it costs too much.

One JSON line per call in .oapw/team/usage/YYYY-MM.jsonl:
    {"at", "task", "agent", "provider", "model", "intent", "input", "output", "cache_read", "cache_write", "usd"}

Prices are US dollars per million tokens. The defaults are Anthropic's list prices (they also apply to
Claude on Foundry); Bedrock, Azure OpenAI and GitHub Models bill their own rates, so set those on the
System page (settings "prices": {"<model>": [input, output]}). A model without a price costs 0 here and
the page says the price is unknown.
"""

from __future__ import annotations

import datetime as dt
import json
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


def _settings() -> dict[str, Any]:
    from oapw.project import home
    try:
        return json.loads((home() / "settings.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def price(model: str) -> tuple[float, float, float, float] | None:
    own = (_settings().get("prices") or {}).get(model)
    if isinstance(own, list | tuple) and len(own) >= 2:
        i, o = float(own[0]), float(own[1])
        return (i, o, float(own[2]) if len(own) > 2 else i * 0.1, float(own[3]) if len(own) > 3 else i * 1.25)
    for frag, p in _PRICES:
        if frag in model:
            return p
    return None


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
                           "cache_write": 0, "unpriced": sorted({r["model"] for r in rows if price(r.get("model", "")) is None})}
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


def budgets() -> dict[str, float]:
    s = _settings()
    return {"run": float(s.get("run_budget_usd") or DEFAULT_RUN_BUDGET),
            "month": float(s.get("month_budget_usd") or DEFAULT_MONTH_BUDGET)}


def check(task: str) -> None:
    """Raise BudgetReached when this run or this month has spent its budget."""
    b = budgets()
    month = totals()["usd"]
    if month >= b["month"]:
        raise BudgetReached(f"monthly model budget reached (${month:.2f} of ${b['month']:.2f}); "
                            "raise it on the System page")
    if task:
        run = totals(task=task)["usd"]
        if run >= b["run"]:
            raise BudgetReached(f"this run's model budget is used up (${run:.2f} of ${b['run']:.2f}); "
                                "raise it on the System page and run again")
