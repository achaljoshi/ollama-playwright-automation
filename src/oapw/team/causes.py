"""Likely cause of a failure: which recent commits probably broke it.

No model is needed. From the failed item's evidence it collects the signals a developer would look
at first — the page and API paths involved, server errors (5xx), console errors, the failing
criteria — and ranks the commits of the last days in the synced repositories (Connections →
GitHub/GitLab/Bitbucket) by:

  * code similarity: the changed files whose code is closest in meaning to the failure (code KB);
  * name overlap: path segments and identifiers from the signals that appear in changed file paths
    or the commit message.

It is a hint for routing the bug to the right person, shown on the run page and added to bug drafts;
the commit list itself is evidence anyone can check.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DAYS = 7
MAX_COMMITS = 300
_ID = re.compile(r"^(\d+|[0-9a-f]{8,}|[0-9a-f-]{36})$", re.I)
_SKIP = {"api", "v1", "v2", "v3", "www", "http", "https", "html", "index", "app", "web", "src", "com", "net",
         "the", "and", "not", "for", "with", "failed", "error", "request", "console", "page", "true", "false"}


def _repos() -> list[Path]:
    from oapw.core.config import get_config
    root = get_config().data_dir / "repos"
    return sorted(p for p in root.iterdir() if (p / ".git").exists()) if root.exists() else []


def recent_commits(days: int = DAYS) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for repo in _repos():
        try:
            log = subprocess.run(
                ["git", "-C", str(repo), "log", f"--since={days} days ago", "--name-only", "--no-merges",
                 "--date=short", "--pretty=format:\x1e%h\x1f%an\x1f%ad\x1f%s"],
                capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        for block in log.split("\x1e"):
            lines = [x for x in block.strip().splitlines() if x.strip()]
            if not lines or lines[0].count("\x1f") != 3:
                continue
            sha, author, date, subject = lines[0].split("\x1f")
            out.append({"repo": repo.name, "sha": sha, "author": author, "date": date, "subject": subject,
                        "files": lines[1:60]})
            if len(out) >= MAX_COMMITS:
                return out
    return out


def _words(text: str) -> set[str]:
    parts = re.split(r"[^A-Za-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text))
    return {p.lower() for p in parts if len(p) >= 3 and not _ID.match(p) and p.lower() not in _SKIP}


def signals(evidence_dir: str | Path | None, criteria: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What the evidence says went wrong: paths, server errors, console errors, failing criteria."""
    sig: dict[str, Any] = {"paths": [], "server_errors": [], "console": [], "criteria": []}
    if not evidence_dir:
        return sig
    d = Path(evidence_dir)
    for f in sorted((d / "http").glob("*.json")) if (d / "http").is_dir() else []:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        path = urlparse(rec.get("url", "")).path
        if path:
            sig["paths"].append(path)
        if int(rec.get("status") or 0) >= 500:
            sig["server_errors"].append(f"{rec.get('method')} {path} → {rec.get('status')}")
    for f in sorted((d / "pages").glob("*.txt")) if (d / "pages").is_dir() else []:
        first = f.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
        if first.startswith("URL: "):
            sig["paths"].append(urlparse(first[5:].strip()).path)
    console = d / "console.txt"
    if console.exists():
        lines = [x for x in console.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
        sig["console"] = lines[:20]
        for line in lines:
            m = re.search(r"(?:request failed|failed): \w+ (https?://\S+)", line)
            if m:
                sig["paths"].append(urlparse(m.group(1)).path)
    sig["criteria"] = [c["criterion"] + " — " + (c.get("explanation") or "")[:300]
                       for c in (criteria or []) if c.get("verdict") == "failed"]
    sig["paths"] = list(dict.fromkeys(p for p in sig["paths"] if p and p != "/"))[:20]
    return sig


async def _code_scores(text: str, files: list[str]) -> dict[str, float]:
    if not files or not text.strip():
        return {}
    try:
        from oapw.knowledge.vector_store import get_knowledge_store
        hits = await get_knowledge_store().search(
            text[:2000], top_k=8, where={"$and": [{"source": "code"}, {"file_path": {"$in": files[:300]}}]})
    except Exception:
        return {}
    out: dict[str, float] = {}
    for h in hits:
        fp = h.metadata.get("file_path", "")
        out[fp] = max(out.get(fp, 0.0), h.score)
    return out


async def rank(sig: dict[str, Any], commits: list[dict[str, Any]], top: int = 3) -> list[dict[str, Any]]:
    words = set()
    for p in sig["paths"]:
        words |= _words(p)
    for line in sig["server_errors"] + sig["console"][:10] + sig["criteria"]:
        words |= _words(line)
    files = sorted({f for c in commits for f in c["files"]})
    text = "\n".join(sig["criteria"] + sig["server_errors"] + sig["paths"] + sig["console"][:5])
    code = await _code_scores(text, files)
    ranked = []
    for c in commits:
        why: list[str] = []
        score = 0.0
        best = max(((code.get(f, 0.0), f) for f in c["files"]), default=(0.0, ""))
        if best[0] >= 0.4:
            score += best[0] * 2
            why.append(f"{best[1]} is close to the failure in meaning ({best[0]:.2f})")
        hits = sorted({w for w in words for f in c["files"] if w in f.lower()})
        if hits:
            score += min(len(hits), 4) * 0.5
            why.append("changed files mention " + ", ".join(hits[:4]))
        subj = sorted(w for w in words if w in c["subject"].lower())
        if subj:
            score += min(len(subj), 3) * 0.4
            why.append("commit message mentions " + ", ".join(subj[:3]))
        if score > 0:
            ranked.append({**c, "files": c["files"][:8], "score": round(score, 2), "why": why})
    ranked.sort(key=lambda x: x["date"], reverse=True)       # newest first among equals
    ranked.sort(key=lambda x: -x["score"])
    return ranked[:top]


async def for_item(item_id: str, days: int = DAYS) -> dict[str, Any]:
    """Signals and the likely commits for a failed work item."""
    from oapw.team.report import task_summary
    from oapw.team import board
    item = board.get_item(item_id)
    if item is None:
        raise KeyError(item_id)
    summary = next((i for i in task_summary(item.task_id)["items"] if i["id"] == item_id), None)
    sig = signals(item.evidence_dir, summary["criteria"] if summary else [])
    commits = recent_commits(days)
    out = {"item": item_id, "days": days, "signals": sig, "commits_checked": len(commits),
           "repos": [p.name for p in _repos()], "likely": await rank(sig, commits) if commits else []}
    if not out["repos"]:
        out["note"] = "No repositories are synced: add GitHub, GitLab or Bitbucket on the Connections page."
    elif not commits:
        out["note"] = f"No commits in the last {days} days in the synced repositories."
    elif not out["likely"]:
        out["note"] = "No recent commit matches the failure's pages, errors or code."
    return out


def as_text(result: dict[str, Any]) -> str:
    """Lines for a bug description."""
    if not result.get("likely"):
        return ""
    lines = ["Likely related changes (last %d days; a hint, not a verdict):" % result["days"]]
    for c in result["likely"]:
        lines.append(f"- {c['repo']} {c['sha']} {c['date']} {c['author']}: {c['subject'][:100]}")
        if c["why"]:
            lines.append(f"  why: {'; '.join(c['why'])}")
    return "\n".join(lines)
