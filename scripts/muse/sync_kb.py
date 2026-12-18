#!/usr/bin/env python3
"""Sync the QA Agent Team knowledge base from Jira, Confluence and Bitbucket.

Run on the Muse host (scheduled, or on demand from the Muse web console):

    python scripts/muse/sync_kb.py [--project SLUG] [--source jira|confluence|bitbucket|all]

Writes ``$OAPW_HOME/muse/status.json`` with per-source last-sync time, counts
and error summaries; the Muse web console reads that file. Exits non-zero
when any source fails or reports errors, but always writes the status file.
Secrets come from the secret backend (see oapw.project.secrets) — nothing
secret is printed or written to the status file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from oapw.project import profile  # noqa: E402


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _status_path() -> Path:
    return profile.home() / "muse" / "status.json"


def _load_status() -> dict:
    try:
        data = json.loads(_status_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_status(status: dict) -> None:
    path = _status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


async def _sync_via_connectors(project: profile.Project, type_: str) -> dict:
    """Sync through the canonical connector path (the same one the web console uses).

    Delegating to ``service.sync_connectors`` keeps credential wiring
    (per-connector site/email/token from the secret backend), incremental
    JQL, deletion reconciliation and error detail identical between the
    console and this runner — and, crucially, persists each connector's
    ``last_sync``/``last_status`` to the project config, which is what makes
    the next Jira sync incremental instead of a full re-ingest. Building
    ingestors directly here previously fell back to legacy
    ``OAPW_ATLASSIAN_*`` config and failed with "credentials not configured"
    on connector-configured projects.
    """
    from oapw.knowledge import connectors, service

    def log(message: str) -> None:
        print(connectors.redact(str(message)), flush=True)

    conns = project.connectors_of(type_, enabled_only=True)
    if not conns:
        return {"total": 0, "added": 0, "failed": 1,
                "errors": [f"no enabled {type_} connector on this project"]}
    results = await service.sync_connectors([c.id for c in conns], log)
    added = failed = 0
    errors: list[str] = []
    for conn in conns:
        summary = results.get(conn.id) or {}
        if "error" in summary:
            failed += 1
            errors.append(f"connector {conn.id}: {connectors.redact(str(summary['error']))[:300]}")
            continue
        added += int(summary.get("added") or 0)
        conn_errors = int(summary.get("errors") or 0)
        failed += conn_errors
        if conn_errors:
            errors.append(f"connector {conn.id}: {conn_errors} ingest error(s); see sync log")
    return {"total": len(conns), "added": added, "failed": failed, "errors": errors}


async def _sync_jira(project: profile.Project) -> dict:
    return await _sync_via_connectors(project, "jira")


async def _sync_confluence(project: profile.Project) -> dict:
    return await _sync_via_connectors(project, "confluence")


async def _sync_bitbucket(project: profile.Project) -> dict:
    from oapw.enterprise.bitbucket_sync import sync_bitbucket

    results = await sync_bitbucket(project)
    errors = [f"{r.repo}: {r.error}" for r in results if r.error]
    return {
        "total": len(results),
        "added": sum(r.chunks_added for r in results),
        "failed": sum(r.errors for r in results),
        "errors": errors,
        "repos": [
            {"repo": r.repo, "sha": r.sha, "skipped_unchanged": r.skipped_unchanged,
             "files_written": r.files_written, "files_indexed": r.files_indexed,
             "chunks_added": r.chunks_added, "errors": r.errors}
            for r in results
        ],
    }


def _kb_chunks() -> int | None:
    try:
        from oapw.knowledge.vector_store import get_knowledge_store

        return int(get_knowledge_store().count())
    except Exception:
        return None


async def run(project_slug: str, source: str) -> int:
    project = profile.activate(project_slug)
    status = _load_status()
    status.update({"project": project.slug, "project_name": project.name})
    sources: dict = status.setdefault("sources", {})
    runners = {"jira": _sync_jira, "confluence": _sync_confluence, "bitbucket": _sync_bitbucket}
    wanted = list(runners) if source == "all" else [source]
    ok = True
    for name in wanted:
        started = _now()
        try:
            outcome = await runners[name](project)
            failed = int(outcome.get("failed") or 0)
            sources[name] = {"last_sync": started, "ok": failed == 0, **outcome}
            ok = ok and failed == 0
        except Exception as exc:                       # one source must not sink the others
            sources[name] = {"last_sync": started, "ok": False, "total": 0, "added": 0,
                             "failed": 1, "errors": [str(exc)[:300]]}
            ok = False
        _write_status(status)                          # progress is visible even mid-run
    status["kb_chunks"] = _kb_chunks()
    status["updated_at"] = _now()
    status["ok"] = ok
    _write_status(status)
    print(json.dumps({"ok": ok, "kb_chunks": status["kb_chunks"],
                      "sources": {k: {"added": v.get("added"), "failed": v.get("failed")}
                                  for k, v in sources.items()}}, indent=2))
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="", help="project slug (default: the active project)")
    parser.add_argument("--source", choices=("jira", "confluence", "bitbucket", "all"), default="all")
    args = parser.parse_args()
    slug = args.project or profile.active_slug()
    if not slug:
        print("no project: pass --project or activate one first", file=sys.stderr)
        return 2
    return asyncio.run(run(slug, args.source))


if __name__ == "__main__":
    raise SystemExit(main())
