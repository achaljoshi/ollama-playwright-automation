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
                "services": sorted({k for e in p.test_environments for k in e.services})}

    @app.put("/api/testdata")
    async def testdata_put(body: dict = Body(...)) -> dict:
        h.no_jobs()
        p = h.need_project()
        try:
            p.test_data = [projects.profile._recipe(r) for r in body.get("recipes", [])]
            projects.save(p)
        except (projects.ProjectError, TypeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.activate(p.slug)
        return {"ok": True, "recipes": len(p.test_data)}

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

        return h.jobs.start("import", f"Import project {slug}", work).view()
