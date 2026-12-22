"""The Dashboard's outcome panels (R2): where things stand, in plain words.

Four cheap aggregations over records the app already holds — approval cards, runs,
the filed-bugs ledger, the Muse sync status file — built for the home page so each
panel can load on its own:

- ``decisions()`` — open approval cards grouped by story, with a by-kind breakdown
  (design decisions vs defect drafts vs knowledge notes vs suite promotions).
  Cards the owner has triaged as held or superseded/duplicates (R7,
  ``oapw.team.triage``) are not live decisions: they leave the groups and are
  reported as parked counts, so this panel, the Approvals page and the sidebar
  badge all count the same live number.
- ``latest_outcomes()`` — the newest run per story with its verdict taken from the
  R1 run-flow derivation (``oapw.team.flow``), never from the task status field,
  which records how the dispatcher plumbing ended, not what testing concluded
  (audit F2). A run with no recorded verdict says so.
- ``defect_summary()`` — read from the R4 defect register (``oapw.team.defects``),
  which unifies bug-draft cards, the filed-bugs ledger and the defects filed
  outside the app (the AJ staging flow, recorded back into the register), so the
  panel's counts include the AJ filings. (``build_defect_summary`` is the older
  cards+ledger builder, kept for its tests.)
- ``kb_health()`` — the chunk count from a single ``COUNT(*)`` on the Chroma sqlite
  file (never ``knowledge.service.stats()``, which cold-loads the whole index and
  blocked the old Dashboard for minutes — audit F1), and per-source sync health
  from ``$OAPW_HOME/muse/status.json``, the file ``scripts/muse/sync_kb.py``
  already writes after every sync (audit F12).

Everything here is read-only and fast: sqlite queries over the team's own tables,
one small JSON file, and (for outcomes) the per-run flow derivation, cached briefly.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

STORY_RE = re.compile(r"(?<![A-Z0-9-])([A-Z]{2,10}-\d+)(?![0-9-])")

KIND_LABELS = {
    "question": "Decision",
    "bug_draft": "Defect draft",
    "kb_proposal": "Knowledge note",
    "promote_script": "Suite promotion",
    "write_approval": "Write approval",
    "jira_comment": "Jira comment",
}
KIND_ORDER = ("question", "bug_draft", "kb_proposal", "promote_script")

SOURCE_LABELS = {"jira": "Jira", "confluence": "Confluence", "bitbucket": "Bitbucket"}
STALE_AFTER = timedelta(hours=26)   # the sync is daily; past ~a day means a run was missed


def _parse_ts(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _days_since(value: str, now: datetime) -> int:
    dt = _parse_ts(value)
    return max(0, (now - dt).days) if dt else 0


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind) or kind.replace("_", " ").capitalize()


# ── Decisions waiting ─────────────────────────────────────────────────────────

def _story_of(card: Any, task_story: dict[str, str]) -> str:
    """The story a card belongs to. Its own run's story wins when that ref is a story
    key (a card's body often *mentions* other stories — the step-order reference in a
    CH-5187 card is not its home); batch runs (BLOSSOM-QA, ACHAL-…) fall through to
    the key named in the card's title, then body, then the run's own label."""
    ref = task_story.get(getattr(card, "task_id", "") or "")
    if ref and STORY_RE.fullmatch(ref):
        return ref
    for text in (getattr(card, "title", ""), getattr(card, "body", "")):
        m = STORY_RE.search(text or "")
        if m:
            return m.group(1)
    return ref or "Other"


def build_decisions(cards: list, tasks: list, now: datetime | None = None) -> dict[str, Any]:
    """Group open cards by story. Pure: takes Card-like and Task-like objects."""
    now = now or datetime.now(UTC)
    task_story = {t.id: (t.source_ref or t.title or t.id) for t in tasks}
    groups: dict[str, list[dict[str, Any]]] = {}
    by_kind: dict[str, int] = {}
    for card in cards:
        if getattr(card, "status", "") != "open":
            continue
        kind = getattr(card, "kind", "") or ""
        by_kind[kind] = by_kind.get(kind, 0) + 1
        groups.setdefault(_story_of(card, task_story), []).append({
            "id": card.id, "kind": kind, "kind_label": _kind_label(kind),
            "title": card.title or "", "asked_at": card.asked_at or "",
            "days_waiting": _days_since(card.asked_at or "", now),
        })
    out_groups = []
    for story, items in groups.items():
        items.sort(key=lambda c: c["asked_at"])
        out_groups.append({"story": story, "count": len(items), "cards": items,
                           "oldest_days": max(c["days_waiting"] for c in items)})
    out_groups.sort(key=lambda g: (g["story"] == "Other", -g["oldest_days"], g["story"]))
    ordered_kinds = [k for k in KIND_ORDER if k in by_kind] + [k for k in by_kind if k not in KIND_ORDER]
    return {"total": sum(by_kind.values()),
            "by_kind": [{"kind": k, "label": _kind_label(k), "count": by_kind[k]} for k in ordered_kinds],
            "groups": out_groups}


def decisions() -> dict[str, Any]:
    from oapw.team import approvals, board, triage
    cards = approvals.list_cards(status="open")
    triage.seed_known(cards)
    states = triage.triage_map()
    parked = {"held": 0, "superseded": 0}
    live = []
    for c in cards:
        state = states.get(c.id, {}).get("state", "")
        if state in parked:
            parked[state] += 1
        else:
            live.append(c)
    out = build_decisions(live, board.list_tasks())
    out["parked"] = parked
    out["open_total"] = len(cards)
    return out


# ── Latest story outcomes ─────────────────────────────────────────────────────

def latest_task_by_story(tasks: list) -> dict[str, Any]:
    """The newest task per story (source_ref, falling back to the title)."""
    by_story: dict[str, Any] = {}
    for t in tasks:
        key = t.source_ref or t.title or t.id
        cur = by_story.get(key)
        if cur is None or (t.created_at, t.id) > (cur.created_at, cur.id):
            by_story[key] = t
    return by_story


def build_outcomes(tasks: list, flow_of: Callable[[str], dict], limit: int = 8,
                   outcome_of: Callable[[str], dict | None] | None = None) -> list[dict[str, Any]]:
    """One row per story: its newest run + that run's verdict. Pure given ``flow_of``.

    A stored testing outcome (R5 — ``outcome_of``) wins over the flow verdict when
    one exists: it is the run's official result, and for a manual outcome it may
    record a verdict the app's own record cannot see (a Muse-session run)."""
    latest = sorted(latest_task_by_story(tasks).values(),
                    key=lambda t: (t.created_at, t.id), reverse=True)[:limit]
    rows = []
    for t in latest:
        try:
            verdict = next(s for s in flow_of(t.id)["stages"] if s["key"] == "verdict")
            row = {"verdict_state": verdict["state"], "verdict_summary": verdict["summary"],
                   "passed": verdict["counts"].get("passed", 0),
                   "failed": verdict["counts"].get("failed", 0),
                   "unverified": verdict["counts"].get("unverified", 0),
                   "outcome": "", "outcome_label": "", "outcome_provenance": ""}
        except Exception:
            row = {"verdict_state": "not_recorded", "passed": 0, "failed": 0, "unverified": 0,
                   "verdict_summary": "No verdict could be read from this run's record.",
                   "outcome": "", "outcome_label": "", "outcome_provenance": ""}
        if outcome_of is not None:
            try:
                view = outcome_of(t.id)
            except Exception:
                view = None
            if view:
                counts = view.get("counts") or {}
                row.update(outcome=view.get("outcome", ""), outcome_label=view.get("label", ""),
                           outcome_provenance=view.get("provenance", ""),
                           passed=counts.get("passed", 0), failed=counts.get("failed", 0),
                           unverified=counts.get("unverified", 0))
        rows.append({"story": t.source_ref or t.title or t.id, "task_id": t.id,
                     "title": t.title or "", "env": t.env or "", "created_at": t.created_at or "",
                     **row})
    return rows


_outcomes_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_OUTCOMES_TTL = 20.0


def latest_outcomes(limit: int = 8) -> list[dict[str, Any]]:
    """Live wrapper: R1 flows for the newest run of each story, cached for a few seconds
    (the flow derivation walks a run's items; the run page itself stays uncached)."""
    from oapw import project as projects
    from oapw.team import board, flow
    slug = ""
    try:
        p = projects.current()
        slug = p.slug if p else ""
    except Exception:
        slug = ""
    hit = _outcomes_cache.get(slug)
    if hit and time.monotonic() - hit[0] < _OUTCOMES_TTL:
        return hit[1]
    from oapw.team import outcomes
    stored = outcomes.stored_map()
    rows = build_outcomes(board.list_tasks(), flow.run_flow, limit,
                          outcome_of=lambda tid: stored.get(tid))
    _outcomes_cache[slug] = (time.monotonic(), rows)
    return rows


# ── Defect summary ────────────────────────────────────────────────────────────

def build_defect_summary(cards: list, tasks: list, filed: list[dict]) -> dict[str, Any]:
    """Bug-draft cards + the filed-bugs ledger. Pure given the three inputs."""
    task_story = {t.id: (t.source_ref or t.title or t.id) for t in tasks}
    drafts = [c for c in cards if getattr(c, "kind", "") == "bug_draft"]
    waiting = sorted((c for c in drafts if c.status == "open"), key=lambda c: c.asked_at or "")
    decided = [c for c in drafts if c.status != "open"]
    return {
        "waiting": len(waiting),
        "waiting_cards": [{"id": c.id, "title": c.title or "",
                           "story": _story_of(c, task_story),
                           "asked_at": c.asked_at or ""} for c in waiting],
        "decided": len(decided),
        "filed_count": len(filed),
        "filed": [{"key": f.get("key", ""), "task_id": f.get("task_id", ""),
                   "story": task_story.get(f.get("task_id", ""), ""),
                   "filed_at": f.get("filed_at", "")} for f in filed],
    }


def defect_summary() -> dict[str, Any]:
    """The panel's numbers come from the R4 defect register (``oapw.team.defects``),
    so defects filed outside the app — the AJ staging-board filings recorded back
    into the register — are counted, and the panel and the Defects page can never
    disagree. ``build_defect_summary`` above remains for its original callers/tests."""
    from oapw.team import defects
    return defects.dashboard_summary(defects.register())


# ── Knowledge base & sync health ──────────────────────────────────────────────

_chunk_cache: dict[str, tuple[tuple[int, int], int]] = {}


def _chunk_count(db_path: Path | None, cache_path: Path | None = None) -> int | None:
    """COUNT(*) over the Chroma sqlite embeddings table — no index load. The count
    itself is milliseconds once read, but on this VM the first cold read of the
    1.6 GB store file takes ~25 s (the page cache is small and shared), so the
    result is cached twice, both keyed on the file's (mtime, size): in-process,
    and on disk next to the project's data, so even a cold service start answers
    instantly while the store is unchanged. Any sync or upload changes the stamp
    and forces a recount — the number can never go stale silently."""
    if db_path is None or not db_path.is_file():
        return None
    try:
        stat = db_path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        key = str(db_path)
        hit = _chunk_cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        if cache_path is not None:
            try:
                saved = json.loads(cache_path.read_text(encoding="utf-8"))
                if (saved.get("mtime_ns"), saved.get("size")) == stamp:
                    count = int(saved["count"])
                    _chunk_cache[key] = (stamp, count)
                    return count
            except (OSError, ValueError, KeyError, TypeError):
                pass
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            count = int(conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0])
        finally:
            conn.close()
        _chunk_cache[key] = (stamp, count)
        if cache_path is not None:
            try:
                cache_path.write_text(json.dumps(
                    {"count": count, "mtime_ns": stamp[0], "size": stamp[1]}), encoding="utf-8")
            except OSError:
                pass
        return count
    except Exception:
        return None


def _default_chroma_db() -> Path | None:
    try:
        from oapw import project as projects
        p = projects.current()
        return Path(p.data_path) / "chroma" / "chroma.sqlite3" if p else None
    except Exception:
        return None


def _default_count_cache() -> Path | None:
    try:
        from oapw import project as projects
        p = projects.current()
        return Path(p.data_path) / "kb-chunk-count.json" if p else None
    except Exception:
        return None


def _default_status_path() -> Path:
    from oapw.project import profile
    return profile.home() / "muse" / "status.json"


def build_kb_health(status: dict | None, chunks: int | None,
                    now: datetime | None = None) -> dict[str, Any]:
    """Sync health from the Muse status file + a pre-counted chunk total. Pure."""
    now = now or datetime.now(UTC)
    warnings: list[str] = []
    sources: list[dict[str, Any]] = []
    last_sync = ""
    if not status:
        warnings.append("No sync record was found — the knowledge base syncs run outside "
                        "the app, and none has reported in yet.")
    else:
        raw = status.get("sources") or {}
        names = [n for n in SOURCE_LABELS if n in raw] + [n for n in raw if n not in SOURCE_LABELS]
        newest: datetime | None = None
        for name in names:
            s = raw.get(name) or {}
            synced = str(s.get("last_sync") or "")
            dt = _parse_ts(synced)
            if dt and (newest is None or dt > newest):
                newest, last_sync = dt, synced
            ok = bool(s.get("ok")) and not int(s.get("failed") or 0)
            sources.append({"name": name, "label": SOURCE_LABELS.get(name, name.capitalize()),
                            "last_sync": synced, "ok": ok,
                            "added": int(s.get("added") or 0), "failed": int(s.get("failed") or 0),
                            # The sync record's own total, passed through untouched
                            # (Bitbucket's is its repository count; the Knowledge
                            # page shows it rather than inventing a chunk mapping).
                            "total": s.get("total") if isinstance(s.get("total"), (int, float)) else None})
            if not ok:
                warnings.append(f"The last {SOURCE_LABELS.get(name, name.capitalize())} sync did not "
                                "finish cleanly — check it before trusting the knowledge base.")
        if newest and now - newest > STALE_AFTER:
            warnings.append("The last recorded sync was over a day ago — today's scheduled "
                            "sync may not have run, or may have failed.")
    return {"chunks": chunks, "sources": sources, "last_sync": last_sync,
            "updated_at": str((status or {}).get("updated_at") or ""), "warnings": warnings}


def kb_health(status_path: Path | None = None, chroma_db: Path | None = None,
              count_cache: Path | None = None) -> dict[str, Any]:
    status_path = status_path or _default_status_path()
    chroma_db = chroma_db if chroma_db is not None else _default_chroma_db()
    count_cache = count_cache if count_cache is not None else _default_count_cache()
    status: dict | None = None
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
        status = data if isinstance(data, dict) else None
    except (OSError, ValueError):
        status = None
    chunks = _chunk_count(chroma_db, count_cache)
    if chunks is None and status:
        chunks = status.get("kb_chunks") if isinstance(status.get("kb_chunks"), int) else None
    return build_kb_health(status, chunks)
