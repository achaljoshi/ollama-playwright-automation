"""Web endpoints for the advanced features: trace viewer, deploy watcher, release go/no-go, likely
causes, owner overrides and lessons, environment comparison, recording a flow, test data, the daily
digest and project bundles. Registered by ``create_app``."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

from oapw import project as projects


def _trace_viewer_dir() -> Path | None:
    try:
        import playwright
        d = Path(playwright.__file__).parent / "driver" / "package" / "lib" / "vite" / "traceViewer"
        return d if (d / "index.html").is_file() else None
    except Exception:
        return None


def register(app: FastAPI, h) -> None:  # noqa: C901 — a flat list of small endpoints

    # ── Trace viewer (Playwright's own, served locally: traces never leave this machine) ──

    @app.get("/trace/{rel:path}")
    async def trace_viewer(rel: str) -> FileResponse:
        root = _trace_viewer_dir()
        if root is None:
            raise HTTPException(404, "The Playwright trace viewer is not installed.")
        path = (root / (rel or "index.html")).resolve()
        if not path.is_file() or not path.is_relative_to(root.resolve()):
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    # ── Likely cause, owner overrides, lessons ────────────────────────────────

    @app.get("/api/item/{item_id}/causes")
    async def item_causes(item_id: str, days: int = 7) -> dict:
        h.need_project()
        from oapw.team import causes
        try:
            return await causes.for_item(item_id.upper(), max(1, min(days, 60)))
        except KeyError as exc:
            raise HTTPException(404) from exc

    @app.post("/api/item/{item_id}/override")
    async def item_override(item_id: str, body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import lessons
        try:
            item = lessons.override(item_id.upper(), body.get("criterion", ""), body.get("verdict", ""), body.get("note", ""))
        except KeyError as exc:
            raise HTTPException(404) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"id": item.id, "verdict": item.verdict}

    @app.get("/api/lessons")
    async def lessons_list() -> list:
        h.need_project()
        from oapw.team import lessons
        return lessons.list_all()

    @app.delete("/api/lessons/{lesson_id}")
    async def lessons_delete(lesson_id: int) -> dict:
        h.need_project()
        from oapw.team import lessons
        lessons.delete(lesson_id)
        return {"ok": True}

    # ── Deploy watcher ────────────────────────────────────────────────────────

    @app.get("/api/deploys")
    async def deploys_state() -> dict:
        p = h.need_project()
        from oapw.team import deploys
        return {"history": deploys.history(40),
                "watched": [{"env": e.name, "version_url": e.version_url, "types": e.deploy_types,
                             "last": deploys.last(e.name)} for e in p.test_environments if e.deploy_watch]}

    @app.post("/api/deploys/check")
    async def deploys_check(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import deploys
        from oapw.team.envs import EnvError
        try:
            out = await deploys.check(body.get("env", ""))
        except (EnvError, deploys.VersionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
        if out.get("changed"):
            h.start_dispatch(loop=False)
        return out

    # ── Release go/no-go ──────────────────────────────────────────────────────

    async def _release(version: str, env: str) -> dict:
        h.need_project()
        from oapw.team import release
        from oapw.team.envs import EnvError
        from oapw.team.stories import StoriesError
        if not version.strip():
            raise HTTPException(400, "Pick a release (fix version).")
        try:
            return await release.report(version.strip(), env)
        except (EnvError, StoriesError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/release/versions")
    async def release_versions() -> list:
        h.need_project()
        from oapw.team import release
        try:
            return await release.versions()
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/release")
    async def release_json(version: str = "", env: str = "") -> dict:
        return await _release(version, env)

    @app.get("/api/release/report.html")
    async def release_html(version: str = "", env: str = "") -> Response:
        from oapw.team import release
        r = await _release(version, env)
        return Response(release.to_html(r), media_type="text/html")

    @app.get("/api/release/report.pdf")
    async def release_pdf(version: str = "", env: str = "") -> Response:
        from oapw.team import release
        r = await _release(version, env)
        pdf = await asyncio.to_thread(lambda: asyncio.run(release.to_pdf(r)))
        name = f"release-{version}-{r['env']}.pdf".replace(" ", "_").replace('"', "")
        return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ── Environment comparison ────────────────────────────────────────────────

    @app.post("/api/compare")
    async def compare_start(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import compare
        from oapw.team.envs import load_env
        a, b = body.get("a", ""), body.get("b", "")
        try:
            load_env(a), load_env(b)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        if a == b:
            raise HTTPException(400, "Pick two different environments.")
        if h.jobs.running("compare"):
            raise HTTPException(409, "A comparison is already running.")

        async def work(log, cancel):
            r = await compare.run(a, b, body.get("paths"), body.get("role", ""), log)
            log(f"{len(r['differences'])} difference(s), {len(r['suite'])} regression case(s) differ")
            return {"id": r["id"]}

        return h.jobs.start("compare", f"Compare {a} and {b}", work).view()

    @app.get("/api/compare")
    async def compare_list() -> list:
        h.need_project()
        from oapw.team import compare
        return compare.history()

    @app.get("/api/compare/{result_id}")
    async def compare_get(result_id: str) -> dict:
        h.need_project()
        from oapw.team import compare
        try:
            return compare.get(result_id)
        except KeyError as exc:
            raise HTTPException(404) from exc

    # ── Teach by showing ──────────────────────────────────────────────────────

    @app.post("/api/record")
    async def record_start(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import recorder
        from oapw.team.envs import load_env
        try:
            env = load_env(body.get("env", "")).name
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        if h.jobs.running("record"):
            raise HTTPException(409, "A recording is already open: finish it first.")

        async def work(log, cancel):
            return await recorder.record(env, body.get("role", ""), body.get("title", ""), log, cancel.is_set)

        return h.jobs.start("record", f"Record a flow on {env}", work).view()

    # ── Test data ─────────────────────────────────────────────────────────────

    @app.get("/api/testdata")
    async def testdata_get() -> dict:
        p = h.need_project()
        return {"recipes": [asdict(r) for r in p.test_data], "envs": [e.name for e in p.test_environments],
                "services": sorted({k for e in p.test_environments for k in e.services}),
                "known": [asdict(k) for k in p.known_data]}

    @app.put("/api/testdata")
    async def testdata_put(body: dict = Body(...)) -> dict:
        h.no_jobs()
        p = h.need_project()
        try:
            p.test_data = [projects.profile._recipe(r) for r in body.get("recipes", [])]
            if "known" in body:
                p.known_data = [projects.profile.known_value(k) for k in body.get("known") or [] if k.get("name")]
            projects.save(p)
        except (projects.ProjectError, TypeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.activate(p.slug)
        return {"ok": True, "recipes": len(p.test_data)}

    @app.post("/api/tasks/{task_id}/test-data")
    async def task_test_data(task_id: str, body: dict = Body(...)) -> dict:
        """Save values a run's cases were missing (Known test data for the run's environment), then run
        again the cases that were waiting for them."""
        p = h.need_project()
        from oapw.team import board
        from oapw.team.case_data import norm
        from oapw.team.report import test_record
        task = board.get_task(task_id.upper())
        if task is None:
            raise HTTPException(404, "No such run")
        values = {norm(k): str(v).strip() for k, v in (body.get("values") or {}).items() if norm(k) and str(v).strip()}
        if not values:
            raise HTTPException(400, "Type at least one value")
        rec = test_record(task.id)
        about = {m["name"]: m.get("about", "") for m in rec.get("missing_data", [])}
        for name, value in values.items():
            p.remember(task.env, name, value, about.get(name, ""))
        try:
            projects.save(p)
        except projects.ProjectError as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.activate(p.slug)
        waiting = {c for m in rec.get("missing_data", []) if m["name"] in values for c in m["cases"]}
        requeued = []
        for c in rec["cases"]:
            if c["id"] not in waiting or not c["runs"]:
                continue
            last = c["runs"][-1]
            if last["stage"] in ("done", "failed", "blocked"):
                board.move(last["item"], "queued", "owner", "re-run: test data added on the run page",
                           attempts=0, verdict="")
                requeued.append(last["item"])
        if requeued:
            h.start_dispatch(loop=False)
        return {"saved": sorted(values), "env": task.env, "requeued": requeued}

    @app.post("/api/testdata/try")
    async def testdata_try(body: dict = Body(...)) -> dict:
        p = h.need_project()
        from oapw.team import board
        from oapw.team.envs import load_env
        name = body.get("recipe", "")
        if p.recipe(name) is None:
            raise HTTPException(400, f"No recipe '{name}'. Save it first.")
        try:
            env = load_env(body.get("env", "")).name
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        task = board.create_task(f"Try test data: {name}", env, source="text")
        smoke = board.add_item(task.id, "smoke", f"Smoke {env}", {"login": True})
        board.add_item(task.id, "test_data", f"Create test data: {name}", {"recipes": [name], "phase": "setup"}, [smoke.id])
        h.start_dispatch(loop=False)
        return {"task": task.id}

    # ── Daily digest ──────────────────────────────────────────────────────────

    @app.get("/api/notify")
    async def notify_get() -> dict:
        p = h.need_project()
        from oapw.team import digest
        return {**asdict(p.notify), "secrets": {k: bool(projects.notify_secret(p.slug, k))
                                                for k in projects.profile.NOTIFY_SECRETS},
                "channels": digest.channels()}

    @app.put("/api/notify")
    async def notify_put(body: dict = Body(...)) -> dict:
        p = h.need_project()
        settings = {k: v for k, v in body.items() if k in projects.NotifyConfig.__dataclass_fields__}
        try:
            p.notify = projects.NotifyConfig(**{**asdict(p.notify), **settings})
            for key, value in (body.get("secrets") or {}).items():
                if value is not None:
                    projects.set_notify_secret(p.slug, key, str(value).strip())
            projects.save(p)
        except (projects.ProjectError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.activate(p.slug)
        return {"ok": True}

    @app.get("/api/notify/preview")
    async def notify_preview() -> dict:
        h.need_project()
        from oapw.team import digest
        return digest.compose()

    @app.post("/api/notify/propose")
    async def notify_propose() -> dict:
        h.need_project()
        from oapw.team import digest
        try:
            return {"card": digest.propose()}
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ── Share a project ───────────────────────────────────────────────────────

    @app.get("/api/project/export")
    async def project_export(full: bool = False) -> Response:
        p = h.need_project()
        from oapw.project import bundle
        data = await asyncio.to_thread(bundle.export, p, full)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{p.slug}-qa-agent-team.zip"'})

    @app.post("/api/projects/import-bundle")
    async def project_import(request: Request) -> dict:
        h.no_jobs()
        from oapw.project import bundle
        data = await request.body()
        if len(data) > 1_500_000_000:
            raise HTTPException(413, "The bundle is too large.")
        try:
            manifest = bundle.read_manifest(data)
        except bundle.BundleError as exc:
            raise HTTPException(400, str(exc)) from exc
        slug = (request.headers.get("x-project-id") or manifest.get("slug") or "").strip().lower()
        if any(x.slug == slug for x in projects.list_projects()):
            raise HTTPException(409, f"A project '{slug}' already exists here: choose another id.")

        async def work(log, cancel):
            return await bundle.import_bundle(data, slug, log)

        return h.jobs.start("import", f"Import project {slug} (quarantined until confirmed)", work).view()

    @app.get("/api/projects/{slug}/bundle-diff")
    async def project_bundle_diff(slug: str) -> dict:
        from oapw.project import bundle
        state = bundle.quarantine_state(slug)
        if state is None:
            raise HTTPException(404, f"Project '{slug}' was not imported from a bundle.")
        return {"slug": slug, "confirmed": state.get("confirmed") or [],
                "quarantined": bundle.is_quarantined(slug), "diff": state.get("diff") or {}}

    @app.post("/api/projects/{slug}/confirm-bundle")
    async def project_confirm_bundle(slug: str, request: Request) -> dict:
        from oapw.project import bundle
        body = await request.json()
        categories = body.get("categories") or list(bundle.CATEGORIES)
        try:
            state = bundle.confirm_quarantine(slug, categories)
        except bundle.BundleError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"slug": slug, "confirmed": state.get("confirmed") or [],
                "quarantined": bundle.is_quarantined(slug)}


def register_integrations(app: FastAPI, h) -> None:  # noqa: C901
    """Automation repository, test mailbox, test management, server logs, locales and the watchers."""
    from dataclasses import asdict

    def _view(p: projects.Project) -> dict[str, Any]:
        from oapw.team import automation
        return {
            "automation": {**asdict(p.automation), "has_token": bool(projects.scoped_secret(p.slug, "automation")),
                           "workspace": str(automation.workspace() / "project")},
            "mailbox": {**asdict(p.mailbox), "has_secret": bool(projects.scoped_secret(p.slug, "mailbox"))},
            "test_management": {**asdict(p.test_management), "has_secret": bool(projects.scoped_secret(p.slug, "tms"))},
            "locales": list(p.locales),
            "stories": {"review_statuses": p.stories.review_statuses, "retest_bugs": p.stories.retest_bugs,
                        "retest_statuses": p.stories.retest_statuses},
            "envs": {e.name: {"logs": asdict(e.logs), "allow_load": e.allow_load, "mode": e.mode,
                              "has_key": bool(projects.scoped_secret(p.slug, f"logs-{e.name}"))}
                     for e in p.test_environments},
            "automated": list(automation.automated().values()),
        }

    @app.get("/api/integrations")
    async def integrations_get() -> dict:
        return _view(h.need_project())

    @app.put("/api/integrations")
    async def integrations_put(body: dict = Body(...)) -> dict:
        h.no_jobs()
        p = h.need_project()
        try:
            for key, cls in (("automation", projects.AutomationRepo), ("mailbox", projects.Mailbox),
                             ("test_management", projects.TestManagement)):
                if key in body:
                    current_value = asdict(getattr(p, key))
                    fields = {k: v for k, v in body[key].items() if k in cls.__dataclass_fields__}
                    setattr(p, key, cls(**{**current_value, **fields}))
            if "locales" in body:
                p.locales = [str(x).strip() for x in body["locales"] if str(x).strip()]
            if "stories" in body:
                for k in ("review_statuses", "retest_bugs", "retest_statuses"):
                    if k in body["stories"]:
                        setattr(p.stories, k, body["stories"][k])
            for name, e in (body.get("envs") or {}).items():
                env = p.environments.get(name)
                if env is None or env.is_production:
                    continue
                if "logs" in e:
                    env.logs = projects.LogSource(**{k: v for k, v in e["logs"].items() if k in projects.LogSource.__dataclass_fields__})
                if "allow_load" in e:
                    env.allow_load = bool(e["allow_load"])
            projects.save(p)
            for scope, value in (body.get("secrets") or {}).items():
                if value:
                    projects.set_scoped_secret(p.slug, scope, str(value).strip())
        except (projects.ProjectError, TypeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _view(projects.activate(p.slug))

    @app.post("/api/integrations/test")
    async def integrations_test(body: dict = Body(...)) -> dict:
        p = h.need_project()
        what = body.get("what", "")
        try:
            if what == "automation":
                from oapw.team import automation
                if not p.automation.repo_url:
                    raise ValueError("add the repository URL first")
                url = automation._auth_url(p.automation)
                code, out = await asyncio.to_thread(automation._run, ["git", "ls-remote", "--heads", url,
                                                                      p.automation.base_branch], automation.workspace(), None, 60)
                if code or not out.strip():
                    raise ValueError(f"cannot read the repository or branch '{p.automation.base_branch}': "
                                     f"{automation._redact(out, url)[-200:]}")
                return {"ok": True, "message": f"connected: branch {p.automation.base_branch} found"}
            if what == "mailbox":
                import datetime as dt

                from oapw.team import mailbox
                await mailbox.messages(p.mailbox, projects.scoped_secret(p.slug, "mailbox"), "probe@example.com",
                                       dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5))
                return {"ok": True, "message": f"{p.mailbox.type} mailbox answered"}
            if what == "logs":
                from oapw.team import logs
                env = p.environments.get(body.get("env", ""))
                if env is None or not env.logs.type:
                    raise ValueError("choose a log source for this environment first")
                msg = await logs.test_connection(env.logs, projects.scoped_secret(p.slug, f"logs-{env.name}"))
                return {"ok": True, "message": msg}
            raise ValueError("what must be automation, mailbox or logs")
        except Exception as exc:
            return {"ok": False, "message": f"{type(exc).__name__}: {str(exc)[:300]}"}

    def _tasks(titles: list[str], env: str, types: list[str], options_for) -> list[str]:
        from oapw.team.envs import EnvError
        from oapw.team.service import create_task
        out = []
        for t in titles:
            try:
                out.append(create_task(t, env, types, options_for(t)).id)
            except (EnvError, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc
        if out:
            h.start_dispatch(loop=False)
        return out

    @app.post("/api/automation")
    async def automate(body: dict = Body(...)) -> dict:
        h.need_project()
        ids = [str(x) for x in body.get("suite_ids", []) if x]
        if not ids:
            raise HTTPException(400, "Pick at least one regression case.")
        return {"tasks": _tasks([f"Automate {', '.join(ids[:5])}" + (" …" if len(ids) > 5 else "")], body.get("env", ""),
                                ["automation"], lambda t: {"suite_ids": ids})}

    @app.post("/api/stories/review")
    async def review(body: dict = Body(...)) -> dict:
        p = h.need_project()
        env = body.get("env") or (p.test_environments[0].name if p.test_environments else "")
        keys = [k.strip().upper() for k in body.get("keys", []) if k.strip()]
        return {"tasks": _tasks(keys, env, ["story_review"], lambda k: {"key": k})}

    @app.post("/api/bugs/retest")
    async def retest(body: dict = Body(...)) -> dict:
        h.need_project()
        keys = [k.strip().upper() for k in body.get("keys", []) if k.strip()]
        if not keys:
            raise HTTPException(400, "Give a bug key, e.g. ABC-123.")
        return {"tasks": _tasks(keys, body.get("env", ""), ["bug_retest"], lambda k: {"bug": k})}

    @app.get("/api/coverage")
    async def coverage(env: str = "") -> dict:
        h.need_project()
        import json as _json

        from oapw.team.store import team_dir
        files = sorted((team_dir() / "coverage").glob("*.json")) if (team_dir() / "coverage").is_dir() else []
        reports = {f.stem: _json.loads(f.read_text(encoding="utf-8")) for f in files}
        return reports if not env else reports.get(env, {})
