"""Ledger — one TSV line per outward or blocked action (an append-only audit trail).

Columns: time, agent, task, action, target. Secrets are masked before anything is written.
"""

from __future__ import annotations

import datetime as dt
import re

from oapw.team.store import ledger_dir, now

_SECRET = re.compile(
    r"(?i)(token|password|passwd|secret|authorization|api[_-]?key|bearer)"
    r"([=:\s\"']+(?:basic|bearer|digest)\s+|[=:\s\"']+)([^\s&\"',;]+)"
)


def mask_keep_lines(text: str) -> str:
    """Mask secret values, keep the text's layout and length (evidence files)."""
    return _SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


def mask(text: str) -> str:
    """Mask secret values and squeeze to one short line (ledger entries)."""
    return " ".join(mask_keep_lines(text).split())[:500]


def log(agent: str, action: str, target: str, task_id: str = "") -> None:
    line = "\t".join([now(), agent or "-", task_id or "-", action, mask(target)])
    path = ledger_dir() / f"{dt.date.today().isoformat()}.tsv"
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def tail(n: int = 20) -> list[str]:
    files = sorted(ledger_dir().glob("*.tsv"))
    lines: list[str] = []
    for path in reversed(files):
        lines = path.read_text(encoding="utf-8").splitlines() + lines
        if len(lines) >= n:
            break
    return lines[-n:]
