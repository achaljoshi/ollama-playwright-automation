"""FastAPI app behind the QA team's web page.

Safety:
  * it binds to 127.0.0.1 only (see ``oapw serve``); hosting puts a tunnel in front;
  * requests whose Host header is not this server are refused (DNS-rebinding);
  * when hosted, a single-user login (``oapw.web.auth``) gates every page and API
    call — the per-run token below is CSRF protection, not authentication;
  * every state-changing request must carry the per-run token embedded in the page, so another web
    site open in the same browser cannot drive it (cross-site request forgery);
  * secrets go into the secret backend and are never returned by any endpoint.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from oapw import project as projects
from oapw.web.jobs import JobManager

STATIC = Path(__file__).parent / "static"
_OLLAMA_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def create_app(port: int = 7130, extra_hosts: tuple[str, ...] = (), start_scheduler: bool = True,
               manage_system: bool = True, auth: bool | None = None) -> FastAPI:
    """``start_scheduler`` and ``manage_system`` (start Ollama with the app, stop it with the app) are
    turned off in tests. ``auth`` forces the login gate on/off; ``None`` resolves it from
    ``OAPW_WEB_AUTH`` / hosted use / an existing password (see ``oapw.web.auth``)."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        from oapw.web import extra, system
        if manage_system and system.settings()["ollama_autostart"] and system.ollama_needed():
            async def bring_up(log, cancel):
                result = await asyncio.to_thread(system.OLLAMA.start)
                log(result["message"])
                return result
            jobs.start("system", "Start Ollama", bring_up)
        if start_scheduler:
            extra.start_scheduler(app.state.helpers)
        yield
        for job in jobs.running():
            job.cancel.set()
        if manage_system and system.OLLAMA.started_here:
            system.OLLAMA.stop()

    app = FastAPI(title="QA Agent Team", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    token = secrets.token_urlsafe(24)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", *extra_hosts}
    jobs = JobManager()
    app.state.token, app.state.jobs = token, jobs

    from oapw.web import auth as web_auth

    auth_enabled = web_auth.resolve_auth_enabled(extra_hosts, auth)
    web_auth_state = web_auth.WebAuth() if auth_enabled else None
    if web_auth_state is not None:
        web_auth_state.start()
    app.state.auth_enabled, app.state.auth = auth_enabled, web_auth_state

    def _set_session_cookie(response: Response, request: Request) -> None:
        assert web_auth_state is not None
        response.set_cookie(
            web_auth.SESSION_COOKIE, web_auth_state.sessions.create(),
            max_age=web_auth.SESSION_TTL_SECONDS, path="/", httponly=True,
            samesite="lax", secure=web_auth.cookie_secure(request),
        )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # 1) Host allowlist (DNS-rebinding) — always first, even for /login.
        if request.headers.get("host", "") not in allowed_hosts:
            return JSONResponse({"detail": "unknown host"}, status_code=403)
        path = request.url.path
        # 2) Login gate (when enabled).
        if web_auth_state is not None and not web_auth.is_public_path(path):
            if web_auth_state.setup_mode:
                if web_auth.is_api_path(path):
                    return JSONResponse({"detail": "setup required"}, status_code=401)
                return RedirectResponse("/setup", status_code=302)
            if not web_auth_state.authenticated(request):
                if web_auth.is_api_path(path):
                    return JSONResponse({"detail": "login required"}, status_code=401)
                return RedirectResponse("/login", status_code=302)
        elif web_auth_state is not None and path == "/login" and web_auth_state.setup_mode:
            return RedirectResponse("/setup", status_code=302)
        # 3) CSRF token for mutations (login/setup posts are exempt: no page token exists yet).
        if (request.method not in ("GET", "HEAD") and path not in ("/login", "/setup")
                and not secrets.compare_digest(request.headers.get("x-oapw-token") or "", token)):
            return JSONResponse({"detail": "missing or wrong token"}, status_code=403)
        return await call_next(request)

    # ── Login / setup / logout ─────────────────────────────────────────────

    def _auth_page(name: str) -> HTMLResponse:
        html = (STATIC / name).read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        if web_auth_state is None or web_auth_state.authenticated(request):
            return RedirectResponse("/", status_code=302)
        return _auth_page("login.html")

    @app.post("/login")
    async def login(request: Request, body: dict[str, Any] = Body(...)):
        if web_auth_state is None:
            return RedirectResponse("/", status_code=303)
        key = web_auth.client_key(request)
        if web_auth_state.limiter.locked(key):
            return JSONResponse({"detail": "too many failed attempts; try again in a few minutes"},
                                status_code=429)
        if not web_auth.verify_password(str(body.get("password", "")), web_auth.get_password_hash()):
            web_auth_state.limiter.record_failure(key)
            return JSONResponse({"detail": "wrong password"}, status_code=401)
        web_auth_state.limiter.reset(key)
        response = RedirectResponse("/", status_code=303)
        _set_session_cookie(response, request)
        return response

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request):
        if web_auth_state is None or not web_auth_state.setup_mode:
            return RedirectResponse("/login" if web_auth_state else "/", status_code=302)
        return _auth_page("setup.html")

    @app.post("/setup")
    async def setup(request: Request, body: dict[str, Any] = Body(...)):
        if web_auth_state is None or not web_auth_state.setup_mode:
            return JSONResponse({"detail": "setup is not pending"}, status_code=409)
        if not web_auth.verify_setup_code(str(body.get("code", ""))):
            web_auth_state.setup_failures += 1
            if web_auth_state.setup_failures >= web_auth.MAX_SETUP_FAILURES:
                web_auth.ensure_setup_code()
                web_auth_state.setup_failures = 0
                return JSONResponse({"detail": "invalid setup code; a new code was generated"},
                                    status_code=403)
            return JSONResponse({"detail": "invalid setup code"}, status_code=403)
        password = str(body.get("password", ""))
        if len(password) < web_auth.MIN_PASSWORD_LEN:
            return JSONResponse(
                {"detail": f"password must be at least {web_auth.MIN_PASSWORD_LEN} characters"},
                status_code=400)
        try:
            web_auth.set_password(password)
        except Exception as exc:  # secret backend read-only (env) or unavailable
            return JSONResponse({"detail": f"could not store the password: {exc}"}, status_code=503)
        web_auth.clear_setup_code()
        web_auth_state.setup_failures = 0
        response = RedirectResponse("/", status_code=303)
        _set_session_cookie(response, request)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        if web_auth_state is not None:
            web_auth_state.sessions.invalidate(request.cookies.get(web_auth.SESSION_COOKIE, ""))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(web_auth.SESSION_COOKIE, path="/")
        return response

    def need_project() -> projects.Project:
        p = projects.current()
        if p is None:
            raise HTTPException(409, "No active project. Create or pick one first.")
        return p

    def no_jobs(kind: str | None = None) -> None:
        if [j for j in jobs.running(kind) if j.kind != "scheduler"]:
            raise HTTPException(409, "Wait for the running job to finish (see Activity).")

    # ── Page ──────────────────────────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        version = str(int(max(p.stat().st_mtime for p in STATIC.iterdir())))
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        html = html.replace("__OAPW_TOKEN__", token).replace("__V__", version)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/static/{name}")
    async def static(name: str) -> FileResponse:
        path = (STATIC / name).resolve()
        if not path.is_file() or path.parent != STATIC.resolve():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/evidence/{rel:path}")
    async def evidence(rel: str) -> FileResponse:
        from oapw.team.store import evidence_root
        root = evidence_root().resolve()
        path = (root / rel).resolve()
        if not path.is_file() or not path.is_relative_to(root):
            raise HTTPException(404)
        return FileResponse(path)

    # ── State ─────────────────────────────────────────────────────────────────

    async def ollama_state() -> dict[str, Any]:
        if time.monotonic() - _OLLAMA_CACHE["at"] < 10 and _OLLAMA_CACHE["value"]:
            return _OLLAMA_CACHE["value"]
        from oapw.core import model_router
        from oapw.core.config import get_config
        from oapw.core.ollama_client import OllamaClient
        from oapw.knowledge.embeddings import backend
        from oapw.llm import registry
        from oapw.web import system as sysmod
        cfg = get_config()
        if not sysmod.ollama_needed():          # a cloud provider and Voyage embeddings: Ollama is not used
            tiers = model_router.tier_models()
            info = registry.PROVIDERS[registry.current()]
            value = {"needed": False, "provider": registry.current(), "provider_label": info.label,
                     "provider_ok": bool(not info.secret or registry.has_secret(info.name)) and bool(tiers["strong"]),
                     "default_model": tiers["fast"], "judge_model": tiers["strong"], "embeddings": backend()}
            _OLLAMA_CACHE.update(at=time.monotonic(), value=value)
            return value
        client = OllamaClient(timeout=3)
        up = await client.is_running()
        models = await client.list_models() if up else []
        tiers = model_router.tier_models()
        judge = tiers["strong"]

        def has(m: str) -> bool:
            return m in models or f"{m}:latest" in models

        info = registry.PROVIDERS[registry.current()]
        value = {"needed": True, "provider": registry.current(), "provider_label": info.label,
                 "provider_ok": bool(not info.secret or registry.has_secret(info.name)) and bool(tiers["strong"]),
                 "embeddings": backend(),
                 "up": up, "models": models, "default_model": tiers["fast"],
                 "default_ok": has(tiers["fast"]), "judge_model": judge, "judge_ok": has(judge),
                 "embed_model": cfg.ollama_embed_model, "embed_ok": any(m.startswith(cfg.ollama_embed_model) for m in models)}
        _OLLAMA_CACHE.update(at=time.monotonic(), value=value)
        return value

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        from oapw.team import approvals
        from oapw.team.store import stop_file
        from oapw.web import system as sysmod
        p = projects.current()
        out: dict[str, Any] = {
            "project": {"slug": p.slug, "name": p.name} if p else None,
            "projects": [{"slug": x.slug, "name": x.name} for x in projects.list_projects()],
            "claude_hosted": sysmod.claude_hosted(),
            "ollama": await ollama_state(),
            "jobs": [j.view(with_log=False) for j in jobs.running()],
            "auto_dispatch": bool(jobs.running("auto-dispatch")),
        }
        if not p or not out["projects"]:
            cwd = Path.cwd()
            out["dotenv"] = str(cwd / ".env") if (cwd / ".env").is_file() else ""
            out["dotenv_data_dir"] = str(cwd / ".oapw") if (cwd / ".oapw").is_dir() else ""
        if p:
            out["stop"] = stop_file().read_text(encoding="utf-8") if stop_file().exists() else None
            # The badge counts live decisions only (R7): cards the owner has
            # triaged as held or superseded/duplicates are parked, not waiting.
            try:
                from oapw.team import triage
                open_cards = approvals.list_cards(status="open")
                triage.seed_known(open_cards)
                out["open_cards"] = triage.live_count(open_cards, triage.triage_map())
            except Exception:
                out["open_cards"] = len(approvals.list_cards(status="open"))
            out["envs"] = [e.name for e in p.test_environments]
            # Row counts behind the foldable nav entries (R8): the client folds
            # a "More tools" entry only while its subsystem is genuinely empty.
            try:
                from oapw.team import compare as compare_mod
                from oapw.team.store import connect as team_connect
                conn = team_connect()
                try:
                    counts = {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])  # noqa: S608 — fixed table names
                              for t in ("suite_cases", "schedules", "deploys")}
                finally:
                    conn.close()
                counts["compare"] = len(compare_mod.history(limit=500))
                out["tools"] = counts
            except Exception:
                out["tools"] = {}
        return out

    # ── Projects ──────────────────────────────────────────────────────────────

    @app.post("/api/projects")
    async def create_project(body: dict = Body(...)) -> dict:
        no_jobs()
        try:
            p = projects.create(body.get("slug", "").strip(), body.get("name", "").strip(), body.get("description", ""))
        except projects.ProjectError as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.set_active(p.slug)
        projects.activate(p.slug)
        return {"slug": p.slug}

    @app.post("/api/projects/import")
    async def import_project(body: dict = Body(...)) -> dict:
        no_jobs()
        env_file = Path(body.get("env_file", "")).expanduser()
        if not env_file.is_file():
            raise HTTPException(400, f"No file at {env_file}")
        hosts = [h.strip() for h in body.get("production_hosts", "").split(",") if h.strip()]
        jql = [q.strip() for q in body.get("jira_jql", "").splitlines() if q.strip()]
        try:
            p = projects.import_from_dotenv(body["slug"].strip(), body["name"].strip(), env_file,
                                            data_dir=body.get("data_dir", "").strip(),
                                            production_hosts=hosts, jira_jql=jql)
        except (projects.ProjectError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.set_active(p.slug)
        projects.activate(p.slug)
        return {"slug": p.slug}

    @app.post("/api/projects/{slug}/activate")
    async def activate(slug: str) -> dict:
        no_jobs()
        try:
            projects.set_active(slug)
            projects.activate(slug)
        except projects.ProjectError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"slug": slug}

    @app.get("/api/project")
    async def get_project() -> dict:
        p = need_project()
        from dataclasses import asdict
        d = p.to_dict()
        d.update(slug=p.slug, data_path=str(p.data_path), environments={
            name: {**{k: v for k, v in asdict(e).items() if k != "name"}, "is_production": e.is_production}
            for name, e in p.environments.items()})
        d["source_weights"] = {**projects.profile.DEFAULT_SOURCE_WEIGHTS, **p.source_weights}
        d["personas"] = [{**pp.__dict__, "has_secret": projects.has_persona_secret(p.slug, pp)} for pp in p.personas]
        d["roles"] = [asdict(r) for r in p.roles]
        d["role_names"] = p.role_names
        d["login"] = asdict(p.login)
        d.pop("knowledge", None)                      # managed on the Connections page
        d["connectors"] = [{"id": c.id, "type": c.type, "name": c.name, "enabled": c.enabled} for c in p.connectors_of()]
        d["stories"] = dict(p.stories.__dict__)
        d["bugs"] = dict(p.bugs.__dict__)
        d["key_pages"] = list(p.key_pages)
        d["credentials"] = _credential_status(p)
        return d

    @app.put("/api/project")
    async def put_project(body: dict = Body(...)) -> dict:
        no_jobs()
        p = need_project()
        from dataclasses import asdict
        body = {k: v for k, v in body.items()
                if k not in ("slug", "data_path", "credentials", "connectors", "role_names", "knowledge")}
        for env in (body.get("environments") or {}).values():
            env.pop("is_production", None)
        for persona in body.get("personas") or []:
            persona.pop("has_secret", None)
        # Each page sends only its own sections; everything else keeps its saved value.
        merged = asdict(p)
        merged.pop("slug")
        merged.update(body)
        merged["knowledge"] = asdict(p.knowledge)     # connectors are edited on their own page only
        try:
            updated = projects.Project.from_dict(p.slug, merged)
            projects.save(updated)
        except (projects.ProjectError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        projects.activate(p.slug)
        return {"ok": True}

    @app.post("/api/personas/verify")
    async def verify_persona(body: dict = Body(...)) -> dict:
        """Sign in as one test user in a real browser (same code the agents use) and show the result."""
        p = need_project()
        persona = next((x for x in p.personas if x.name == body.get("name")), None)
        if persona is None:
            raise HTTPException(404, "Save the user first.")
        from oapw.team.envs import EnvError, load_env
        try:
            env = load_env(persona.env)
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from exc
        password = projects.persona_secret(p.slug, persona)
        if not password:
            return {"ok": False, "message": "No password stored for this user yet."}
        from oapw.web.verify import verify_sign_in
        return await asyncio.to_thread(verify_sign_in, p, env, persona, password)

    @app.post("/api/roles/discover")
    async def discover_roles(body: dict = Body(...)) -> dict:
        need_project()
        from oapw.team.envs import EnvError
        from oapw.team.service import create_task as make
        try:
            task = make(f"Discover what each role sees on {body.get('env', '')}", body.get("env", ""),
                        ["access"], {"discover": True})
        except (EnvError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        start_dispatch(loop=False, headless=not body.get("show_browser"))
        return {"task": task.__dict__}

    @app.post("/api/project/persona-secret")
    async def persona_secret(body: dict = Body(...)) -> dict:
        p = need_project()
        persona = next((x for x in p.personas if x.name == body.get("name") and x.env == body.get("env")), None)
        if persona is None:
            raise HTTPException(404, "Save the persona first.")
        if body.get("password"):
            projects.set_persona_secret(p.slug, persona, body["password"])
        else:
            projects.delete_persona_secret(p.slug, persona)
        return {"has_secret": projects.has_persona_secret(p.slug, persona)}

    @app.post("/api/credentials/{kind}")
    async def set_credential(kind: str, body: dict = Body(...)) -> dict:
        p = need_project()
        user, secret = body.get("user", "").strip(), body.get("token", "")
        if not user or not secret:
            raise HTTPException(400, "User and token are both required.")
        if kind == "atlassian":
            from oapw.enterprise.atlassian_client import AtlassianClient
            AtlassianClient.save_token(user, secret)
        elif kind == "bitbucket":
            from oapw.enterprise.connectors.bitbucket import save_credential
            save_credential(user, secret)
        else:
            raise HTTPException(404)
        return _credential_status(p)

    # ── Knowledge base ────────────────────────────────────────────────────────

    @app.get("/api/kb/stats")
    async def kb_stats() -> dict:
        need_project()
        from oapw.knowledge import service as kb
        return await asyncio.to_thread(kb.stats)

    @app.get("/api/kb/search")
    async def kb_search(q: str, source: str = "") -> list:
        need_project()
        from oapw.knowledge import service as kb
        try:
            return await kb.search(q, source or None)
        except Exception as exc:
            raise HTTPException(503, f"Search failed (is Ollama running?): {exc}") from exc

    # ── Jobs ──────────────────────────────────────────────────────────────────

    @app.get("/api/jobs")
    async def list_jobs() -> list:
        return [j.view(with_log=False) for j in jobs.all()[:30]]

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        return job.view()

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        job.cancel.set()
        return job.view(with_log=False)

    # ── Tasks and the dispatcher ──────────────────────────────────────────────

    def start_dispatch(loop: bool, headless: bool = True) -> dict:
        if jobs.running("dispatch") or jobs.running("auto-dispatch"):
            return {"started": False, "detail": "the dispatcher is already running"}
        from oapw.team import dispatcher

        async def work(log, cancel):
            while True:
                report = await dispatcher.dispatch_once(headless=headless)
                if report.stopped:
                    log("STOP is set: nothing runs until you resume.")
                parts = [f"ran {', '.join(report.ran)}" if report.ran else "",
                         f"blocked {', '.join(report.blocked)}" if report.blocked else "",
                         f"resumed {', '.join(report.resumed)}" if report.resumed else "",
                         f"applied {len(report.applied)} answer(s)" if report.applied else ""]
                if any(parts):
                    log("; ".join(p for p in parts if p))
                if not loop or cancel.is_set() or report.stopped:
                    return None
                for _ in range(15):
                    if cancel.is_set():
                        return None
                    await asyncio.sleep(1)

        kind = "auto-dispatch" if loop else "dispatch"
        job = jobs.start(kind, "Auto-run (every 15 s)" if loop else "Run pending work", work)
        return {"started": True, "job": job.view(with_log=False)}

    @app.get("/api/tasks")
    async def list_tasks() -> list:
        need_project()
        from oapw.team import board, outcomes
        tasks = list(reversed(board.list_tasks()))
        views = await asyncio.to_thread(outcomes.outcomes_for, [t.id for t in tasks])
        out = []
        for t in tasks:
            items = board.list_items(t.id)
            view = views[t.id]
            counts = view["counts"]
            # The headline numbers are the testing outcome's counts — every item
            # type, from the test record (audit F7: this list used to count only
            # functional/api items, so externally driven runs showed blanks).
            out.append({**t.__dict__, "items": len(items),
                        "passed": counts.get("passed", 0),
                        "failed": counts.get("failed", 0),
                        "unverified": counts.get("unverified", 0),
                        "running": sum(i.stage in ("running", "queued", "review") for i in items),
                        "outcome": view})
        return out

    @app.post("/api/tasks")
    async def create_task(body: dict = Body(...)) -> dict:
        need_project()
        from oapw.team.envs import EnvError
        from oapw.team.service import create_task as make
        try:
            task = make(body.get("title", ""), body.get("env", ""), body.get("types") or [], body.get("options") or {})
        except (EnvError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        started = start_dispatch(loop=False, headless=not body.get("show_browser")) if body.get("run", True) else {}
        return {"task": task.__dict__, "dispatch": started}

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> dict:
        need_project()
        from oapw.team.report import task_summary, test_record

        def with_record(tid: str) -> dict:
            s = task_summary(tid)
            s["record"] = test_record(tid, s)
            try:   # the run-flow stepper (R1): derived from the same records, never blocks the page
                from oapw.team import flow
                s["flow"] = flow.run_flow(tid, s, s["record"])
            except Exception:
                s["flow"] = None
            try:   # the testing outcome (R5): the stored one wins; the page's
                # outcome editor posts back to /api/tasks/{id}/outcome
                from oapw.team import outcomes
                s["outcome"] = outcomes.stored_outcome(tid) or outcomes.derived_view(
                    tid, s["task"], s.get("items") or [], s["record"])
                s["outcome_options"] = [{"key": k, "label": label} for k, label in outcomes.OUTCOMES]
            except Exception:
                s["outcome"] = None
                s["outcome_options"] = []
            return s
        try:
            s = await asyncio.to_thread(with_record, task_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc
        # R11: the flow, outcome and record above were derived from the full
        # item list; the payload itself carries only the first page of items
        # (the rest comes from /api/tasks/{id}/items) and the latest events
        # page, each with its total.
        from oapw.team import board as board_mod
        from oapw.team.report import EVENTS_PAGE, ITEMS_PAGE
        s["items_total"] = len(s["items"])
        s["items"] = s["items"][:ITEMS_PAGE]
        s["items_offset"] = 0
        s["items_limit"] = ITEMS_PAGE
        s["events_total"] = await asyncio.to_thread(board_mod.event_count, task_id.upper())
        s["events_offset"] = 0
        s["events_limit"] = EVENTS_PAGE
        return s

    @app.get("/api/tasks/{task_id}/items")
    async def task_items_page(task_id: str, offset: int = 0, limit: int = 100) -> dict:
        need_project()
        from oapw.team.report import task_items
        try:
            return await asyncio.to_thread(task_items, task_id.upper(), offset, limit)
        except KeyError as exc:
            raise HTTPException(404) from exc

    @app.get("/api/tasks/{task_id}/items/{item_id}")
    async def task_item_one(task_id: str, item_id: str) -> dict:
        need_project()
        from oapw.team.report import task_item
        try:
            view = await asyncio.to_thread(task_item, task_id.upper(), item_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc
        if view is None:
            raise HTTPException(404, f"No item {item_id} in {task_id}")
        return view

    @app.get("/api/tasks/{task_id}/events")
    async def task_events_page(task_id: str, offset: int = 0, limit: int = 200) -> dict:
        need_project()
        from oapw.team.report import task_events
        try:
            return await asyncio.to_thread(task_events, task_id.upper(), offset, limit)
        except KeyError as exc:
            raise HTTPException(404) from exc

    @app.get("/api/tasks/{task_id}/test-record.md")
    async def task_test_record(task_id: str) -> Response:
        need_project()
        from oapw.team.report import save_test_record
        try:
            folder = await asyncio.to_thread(save_test_record, task_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc
        return Response((folder / "test-record.md").read_text(encoding="utf-8"), media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{task_id.upper()}-test-record.md"'})

    @app.get("/api/tasks/{task_id}/report.html")
    async def task_report(task_id: str) -> Response:
        need_project()
        from oapw.team.report import html_report
        html = await asyncio.to_thread(html_report, task_id.upper())
        return Response(html, media_type="text/html",
                        headers={"Content-Disposition": f'attachment; filename="{task_id}-report.html"'})

    @app.get("/api/tasks/{task_id}/junit.xml")
    async def task_junit(task_id: str) -> Response:
        need_project()
        from oapw.team.report import junit
        return Response(await asyncio.to_thread(junit, task_id.upper()), media_type="application/xml",
                        headers={"Content-Disposition": f'attachment; filename="{task_id}-junit.xml"'})

    # ── Reports from the run (R3): test-evidence / defect-evidence PDFs + evidence pack ──

    def _not_jira_ready(hits: list) -> HTTPException:
        found = "; ".join(f"{h['rule']} (“{h['sample']}”)" for h in hits)
        return HTTPException(422, f"Not Jira-ready: the banned-term scan found {found}. "
                                  "The file was not served — the internal PDF has the same content with the run's own references kept.")

    @app.get("/api/tasks/{task_id}/reports")
    async def task_reports(task_id: str) -> dict:
        need_project()
        from oapw.team import reports
        try:
            return await asyncio.to_thread(reports.reports_listing, task_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc

    @app.get("/api/tasks/{task_id}/reports/test-evidence.pdf")
    async def task_test_evidence(task_id: str) -> Response:
        need_project()
        from oapw.team import reports
        try:
            pdf, name, _ = await reports.test_pdf(task_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/tasks/{task_id}/reports/test-evidence-jira.pdf")
    async def task_test_evidence_jira(task_id: str) -> Response:
        need_project()
        from oapw.team import reports
        try:
            pdf, name, hits = await reports.test_pdf(task_id.upper(), jira=True)
        except KeyError as exc:
            raise HTTPException(404) from exc
        if hits:
            raise _not_jira_ready(hits)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}"',
                                 "X-Jira-Ready-Scan": "clean"})

    @app.get("/api/tasks/{task_id}/reports/defect-{card_id}.pdf")
    async def task_defect_evidence(task_id: str, card_id: str) -> Response:
        need_project()
        from oapw.team import reports
        try:
            pdf, name, _ = await reports.defect_pdf(task_id.upper(), card_id.upper())
        except KeyError as exc:
            raise HTTPException(404) from exc
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/tasks/{task_id}/reports/defect-{card_id}-jira.pdf")
    async def task_defect_evidence_jira(task_id: str, card_id: str) -> Response:
        need_project()
        from oapw.team import reports
        try:
            pdf, name, hits = await reports.defect_pdf(task_id.upper(), card_id.upper(), jira=True)
        except KeyError as exc:
            raise HTTPException(404) from exc
        if hits:
            raise _not_jira_ready(hits)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}"',
                                 "X-Jira-Ready-Scan": "clean"})

    @app.get("/api/tasks/{task_id}/reports/evidence-pack.zip")
    async def task_evidence_pack(task_id: str) -> FileResponse:
        need_project()
        import tempfile

        from starlette.background import BackgroundTask

        from oapw.team import board, reports
        fd, tmp = tempfile.mkstemp(prefix=f"{task_id.lower()}-evidence-", suffix=".zip")
        import os
        os.close(fd)
        try:
            await asyncio.to_thread(reports.build_evidence_pack, task_id.upper(), Path(tmp))
            task = await asyncio.to_thread(board.get_task, task_id.upper())
            if task is None:
                raise KeyError(task_id)
            name = reports.pack_name(task.__dict__)
        except KeyError as exc:
            Path(tmp).unlink(missing_ok=True)
            raise HTTPException(404) from exc
        return FileResponse(tmp, media_type="application/zip",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'},
                            background=BackgroundTask(Path(tmp).unlink, missing_ok=True))

    @app.post("/api/dispatcher/run")
    async def run_now(body: dict = Body(default={})) -> dict:
        need_project()
        return start_dispatch(loop=False, headless=not body.get("show_browser"))

    @app.post("/api/dispatcher/auto")
    async def auto(body: dict = Body(...)) -> dict:
        need_project()
        if body.get("on"):
            return start_dispatch(loop=True, headless=not body.get("show_browser"))
        for job in jobs.running("auto-dispatch"):
            job.cancel.set()
        return {"started": False}

    @app.post("/api/stop")
    async def stop(body: dict = Body(...)) -> dict:
        need_project()
        from oapw.team import dispatcher
        dispatcher.stop(body.get("reason") or "stopped from the web page")
        return {"stop": True}

    @app.post("/api/resume")
    async def resume() -> dict:
        need_project()
        from oapw.team import dispatcher
        dispatcher.resume()
        return {"stop": False}

    # ── Approvals ─────────────────────────────────────────────────────────────

    @app.get("/api/cards")
    async def cards(all: bool = False) -> list:  # noqa: A002
        need_project()
        from oapw.team import approvals
        cs = approvals.list_cards() if all else approvals.list_cards(status="open")
        return [{**c.__dict__, "state": c.state, "answer_label": c.answer_label} for c in reversed(cs)]

    # ── Approvals triage (R7): held / superseded states over the open cards ──

    @app.get("/api/cards/triage")
    async def cards_triage() -> dict:
        need_project()
        from oapw.team import triage
        return await asyncio.to_thread(triage.approvals_view)

    @app.post("/api/cards/{card_id}/triage")
    async def card_set_triage(card_id: str, body: dict = Body(...)) -> dict:
        need_project()
        from oapw.team import triage
        try:
            return await asyncio.to_thread(
                triage.set_triage, card_id.upper(), (body.get("state") or "").strip())
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/cards/{card_id}/answer")
    async def answer(card_id: str, body: dict = Body(...)) -> dict:
        need_project()
        from oapw.team import approvals
        edit = None
        existing = approvals.get(card_id)
        if existing and existing.kind in ("kb_proposal", "bug_draft") and body.get("text"):
            edit = {"text": body["text"]} if existing.kind == "kb_proposal" else {"description": body["text"]}
        try:
            card = approvals.answer(card_id, int(body.get("option", 0)), body.get("note", ""), payload_update=edit)
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        start_dispatch(loop=False)          # apply it and resume the waiting work now
        return {**card.__dict__, "state": card.state}

    # ── Activity ──────────────────────────────────────────────────────────────

    @app.get("/api/activity")
    async def activity() -> dict:
        need_project()
        from oapw.core import model_router
        from oapw.team import agents as registry
        from oapw.team import ledger
        from oapw.team.config import agent_config, agent_model, team_config
        registry.load_builtin()
        agents = []
        for name in registry.names():
            cfg = agent_config(name)
            cls = registry.get(name)
            agents.append({"name": name, "model": agent_model(name), "intent": model_router.intent_for_agent(name),
                           "writes": cfg.writes,
                           "budget_s": cfg.budget_s, "attempts": cfg.max_attempts,
                           "description": cls.description if cls else ""})
        return {"ledger": list(reversed(ledger.tail(80))), "agents": agents,
                "max_parallel": team_config().max_parallel,
                "jobs": [j.view(with_log=False) for j in jobs.all()[:20]]}

    from types import SimpleNamespace

    from oapw.web import extra
    helpers = SimpleNamespace(jobs=jobs, need_project=need_project, no_jobs=no_jobs, start_dispatch=start_dispatch)
    extra.register(app, helpers)
    extra.register_system(app, helpers, port=port, workdir=Path.cwd())
    from oapw.web import advanced
    advanced.register(app, helpers)
    advanced.register_integrations(app, helpers)
    app.state.helpers = helpers
    return app


def _credential_status(p: projects.Project) -> dict[str, Any]:
    out: dict[str, Any] = {}
    email = p.knowledge.atlassian_email
    try:
        import keyring
        out["atlassian"] = bool(email and keyring.get_password("oapw:atlassian", email))
    except Exception:
        out["atlassian"] = False
    try:
        from oapw.enterprise.connectors.bitbucket import load_credential
        out["bitbucket"] = bool(p.knowledge.bitbucket_username and load_credential(p.knowledge.bitbucket_username))
    except Exception:
        out["bitbucket"] = False
    return out
