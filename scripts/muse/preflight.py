#!/usr/bin/env python3
"""Preflight gate before a story run on the Muse host.

    python scripts/muse/preflight.py [--project SLUG]

Checks (presence/reachability only — secret values are never printed):
OAPW_HOME writable, project loads, Voyage key present, embeddings backend is
Voyage, every test-environment URL answers HTTPS, persona secrets present for
configured personas, knowledge base non-empty. Writes
``$OAPW_HOME/muse/preflight.json`` and exits 0 only when every check passes.
Story runs from Muse chat and from the Muse web console both gate on this.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import httpx  # noqa: E402

from oapw.project import profile  # noqa: E402


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


async def _reachable(url: str) -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url)
        return True, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:160]}"


async def run(project_slug: str) -> int:
    checks: list[dict] = []
    home = profile.home()
    probe = home / "muse" / ".preflight-probe"
    try:
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        checks.append(_check("oapw_home_writable", True, str(home)))
    except OSError as exc:
        checks.append(_check("oapw_home_writable", False, str(exc)[:160]))

    try:
        project = profile.activate(project_slug)
        checks.append(_check("project_loads", True, project.slug))
    except Exception as exc:
        checks.append(_check("project_loads", False, str(exc)[:200]))
        return _finish(checks)

    from oapw.knowledge import embeddings

    checks.append(_check("voyage_key_present", bool(embeddings.voyage_key()),
                         "secret backend / VOYAGE_API_KEY (value not shown)"))
    backend = embeddings.backend()
    checks.append(_check("embeddings_backend_voyage", backend == "voyage", backend))

    for env in project.test_environments:            # production is never probed for testing
        for service, url in sorted(env.services.items()):
            ok, detail = await _reachable(url)
            checks.append(_check(f"env_reachable:{env.name}/{service}", ok, f"{url} → {detail}"))
    if not project.test_environments:
        checks.append(_check("test_environments_configured", False, "no non-production environments"))

    for persona in project.personas:
        if persona.enabled:
            checks.append(_check(f"persona_secret:{persona.env}/{persona.name}",
                                 profile.has_persona_secret(project.slug, persona), "presence only"))

    try:
        from oapw.knowledge.vector_store import get_knowledge_store

        chunks = int(get_knowledge_store().count())
        checks.append(_check("kb_non_empty", chunks > 0, f"{chunks} chunks"))
    except Exception as exc:
        checks.append(_check("kb_non_empty", False, str(exc)[:200]))

    return _finish(checks)


def _finish(checks: list[dict]) -> int:
    ok = all(c["ok"] for c in checks)
    payload = {"ok": ok, "checked_at": datetime.now(UTC).isoformat(timespec="seconds"), "checks": checks}
    path = profile.home() / "muse" / "preflight.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    for c in checks:
        print(f"{'PASS' if c['ok'] else 'FAIL'}  {c['name']}" + (f"  ({c['detail']})" if c["detail"] else ""))
    print(f"preflight: {'ok' if ok else 'FAILED'} → {path}")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="", help="project slug (default: the active project)")
    args = parser.parse_args()
    slug = args.project or profile.active_slug()
    if not slug:
        print("no project: pass --project or activate one first", file=sys.stderr)
        return 2
    return asyncio.run(run(slug))


if __name__ == "__main__":
    raise SystemExit(main())
