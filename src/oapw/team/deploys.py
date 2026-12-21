"""Deploy watcher — notices a new build on a test environment and tests it, without anyone asking.

Turned on per environment (Setup → Environments → "Test new builds automatically"). Every two
minutes the app reads the environment's version:

  * from a version URL, if you give one (``/version``, ``/health``, ``/actuator/info`` …): a regex
    with one group, or a JSON key path such as ``build.version``; without either, a field named
    version/build/buildNumber/commit/sha/release anywhere in the JSON;
  * otherwise from the web app itself: the names of its script and style bundles, which change with
    every front-end build (``main.4f9c2b.js``).

The first reading is the baseline. When it changes, a run is created with the environment's chosen
types (default: health check + the regression cases affected by recent code changes), and the
deploy is listed with its run on the Schedules page. Production is never read or tested.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from oapw.team import ledger
from oapw.team.store import connect, now

_ASSET = re.compile(r"""(?:src|href)=["']([^"']+\.(?:js|css)(?:\?[^"']*)?)["']""", re.I)
_VERSION_KEYS = ("version", "buildVersion", "build", "buildNumber", "build_number", "release", "commit", "sha",
                 "gitCommit", "git_commit", "revision")


class VersionError(RuntimeError):
    pass


def _find_key(data: Any) -> str:
    if isinstance(data, dict):
        for k in _VERSION_KEYS:
            if k in data and isinstance(data[k], str | int | float) and str(data[k]).strip():
                return str(data[k]).strip()
        for v in data.values():
            found = _find_key(v)
            if found:
                return found
    if isinstance(data, list):
        for v in data[:20]:
            found = _find_key(v)
            if found:
                return found
    return ""


def parse_version(text: str, pattern: str = "") -> str:
    """The version in a response body, by regex, JSON key path, or a well-known key."""
    if pattern and "(" in pattern:
        m = re.search(pattern, text)
        if not m:
            raise VersionError(f"the pattern {pattern!r} did not match")
        return m.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if pattern:
        if data is None:
            raise VersionError("the version URL did not return JSON for the key path")
        cur: Any = data
        for part in pattern.split("."):
            if isinstance(cur, list) and part.isdigit():
                cur = cur[int(part)] if int(part) < len(cur) else None
            elif isinstance(cur, dict):
                cur = cur.get(part)
            else:
                cur = None
        if cur is None:
            raise VersionError(f"no value at {pattern}")
        return str(cur).strip()
    if data is not None:
        found = _find_key(data)
        if found:
            return found
    text = text.strip()
    if 0 < len(text) <= 80 and "\n" not in text:
        return text
    return "body:" + hashlib.blake2b(text.encode(), digest_size=6).hexdigest()


def asset_fingerprint(html: str, base_url: str) -> str:
    assets = sorted({urlparse(urljoin(base_url, a)).path for a in _ASSET.findall(html)})
    if not assets:
        raise VersionError("the web app's page lists no script or style bundles to fingerprint")
    return "assets:" + hashlib.blake2b("\n".join(assets).encode(), digest_size=6).hexdigest()


async def read_version(env_name: str) -> tuple[str, str]:
    """(version, where it came from) for a test environment. Refuses production."""
    from oapw.project import current
    from oapw.team.envs import is_prod_host, load_env
    profile = load_env(env_name)                    # refuses production environments
    project = current()
    env = project.environments.get(profile.name) if project else None
    url = (env.version_url if env else "") or profile.web_url
    if not url:
        raise VersionError("no version URL and no web app URL")
    if is_prod_host(urlparse(url).hostname):
        raise VersionError("that URL is a production host")
    from oapw.team.policy import PolicyViolation, fetch
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await fetch(c, "GET", url, headers={"Accept": "application/json, text/html"})
    except PolicyViolation as exc:
        raise VersionError(f"the URL's redirect was refused: {exc}") from exc
    if is_prod_host(urlparse(str(r.url)).hostname):
        raise VersionError("the URL redirected to a production host")
    if r.status_code >= 400:
        raise VersionError(f"{url} answered HTTP {r.status_code}")
    if env and env.version_url:
        return parse_version(r.text, env.version_pattern), url
    return asset_fingerprint(r.text, str(r.url)), f"{url} (bundle names)"


def last(env: str) -> dict[str, Any] | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM deploys WHERE env=? ORDER BY rowid DESC LIMIT 1", (env,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def record(env: str, version: str, task_id: str = "", note: str = "") -> None:
    conn = connect()
    try:
        conn.execute("INSERT INTO deploys (env, version, seen_at, task_id, note) VALUES (?,?,?,?,?)",
                     (env, version[:200], now(), task_id, note[:300]))
    finally:
        conn.close()


def _set_task(env: str, version: str, task_id: str) -> None:
    """Backfill the task id on the newest deploy row for env+version (issue #13:
    the row is written before the task exists, so a crash between the two steps
    leaves a recoverable intent instead of a duplicate task next poll)."""
    conn = connect()
    try:
        conn.execute(
            "UPDATE deploys SET task_id=? WHERE rowid = (SELECT MAX(rowid) FROM deploys"
            " WHERE env=? AND version=?)",
            (task_id, env, version[:200]))
    finally:
        conn.close()


def _open_task_for(env: str, version: str) -> str:
    """The still-live task already created for this env+version, if any."""
    from oapw.team import board
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT task_id FROM deploys WHERE env=? AND version=? AND task_id != ''"
            " ORDER BY rowid DESC", (env, version[:200])).fetchall()
    finally:
        conn.close()
    for row in rows:
        task = board.get_task(row["task_id"])
        if task is not None and task.status not in ("done", "failed"):
            return task.id
    return ""


def history(limit: int = 30) -> list[dict[str, Any]]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM deploys ORDER BY rowid DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


async def check(env_name: str) -> dict[str, Any]:
    """Read the version once; create a run if it changed. Returns what happened."""
    from oapw.project import current
    from oapw.team.service import create_task
    project = current()
    env = project.environments.get(env_name) if project else None
    version, where = await read_version(env_name)
    before = last(env_name)
    if before is None:
        record(env_name, version, note=f"baseline from {where}")
        return {"env": env_name, "version": version, "changed": False, "note": "first reading (baseline)"}
    if before["version"] == version:
        if not before["task_id"] and str(before.get("note", "")).startswith("was "):
            # A previous poll recorded this version's intent but crashed
            # before creating its task: create it now instead of losing it.
            types = [t for t in (env.deploy_types if env else []) if t] or ["smoke", "regression"]
            options = {"since_days": 2} if "regression" in types else {}
            task = create_task(f"New build on {env_name}: {version}"[:200], env_name, types, options)
            _set_task(env_name, version, task.id)
            ledger.log("deploy-watcher", "new-build",
                       f"{env_name}: recovered intent → {version} → {task.id}", task.id)
            return {"env": env_name, "version": version, "changed": True, "task": task.id}
        return {"env": env_name, "version": version, "changed": False}
    # Issue #13: a version endpoint that flaps between two bodies must not
    # storm a task every poll — if a task for this exact version is still
    # open, or the latest row is an unfulfilled intent for it, reuse/recover.
    open_task = _open_task_for(env_name, version)
    if open_task:
        return {"env": env_name, "version": version, "changed": False, "task": open_task,
                "note": f"a run for this build is already open ({open_task})"}
    types = [t for t in (env.deploy_types if env else []) if t] or ["smoke", "regression"]
    options = {"since_days": 2} if "regression" in types else {}
    # Record the intent first, then create, then backfill: a crash in between
    # is recovered on the next poll (the row above is found by _open_task_for's
    # sibling check in `last()` consumers via this same path next time, since
    # before["version"] will equal this version only after backfill — until
    # then the version still differs from the previous *completed* row).
    record(env_name, version, "", f"was {before['version']}")
    task = create_task(f"New build on {env_name}: {version}"[:200], env_name, types, options)
    _set_task(env_name, version, task.id)
    ledger.log("deploy-watcher", "new-build", f"{env_name}: {before['version']} → {version} → {task.id}", task.id)
    return {"env": env_name, "version": version, "changed": True, "task": task.id, "was": before["version"]}


async def tick(log=None) -> list[str]:
    """Check every watched environment; returns the ids of the runs created."""
    from oapw.project import current
    project = current()
    if project is None:
        return []
    created = []
    for env in project.test_environments:
        if not env.deploy_watch:
            continue
        try:
            out = await check(env.name)
        except Exception as exc:
            if log:
                log(f"deploy watcher: {env.name}: {exc}")
            continue
        if out.get("changed"):
            created.append(out["task"])
            if log:
                log(f"new build on {env.name}: {out['was']} → {out['version']} → run {out['task']}")
    return created
