"""Web endpoints for connectors, the KB explorer, uploads, stories, the regression suite, schedules,
insights and Ask — plus the background scheduler. Registered by ``create_app``."""

from __future__ import annotations

import asyncio
import base64
import os
import re
from dataclasses import asdict
from typing import Any

from fastapi import Body, FastAPI, HTTPException

from oapw import project as projects


def _materialize(p: projects.Project) -> projects.Project:
    """Turn legacy Jira/Confluence/repo fields into real connectors before editing them."""
    if not p.knowledge.connectors:
        p.knowledge.connectors = p.connectors_of()
        p.knowledge.jira_jql, p.knowledge.confluence_cql, p.knowledge.repos = [], [], []
    return p


def _conn_view(p: projects.Project, c: projects.ConnectorConfig) -> dict[str, Any]:
    from oapw.knowledge import connectors
    t = connectors.TYPES.get(c.type)
    secrets = {f.key: bool(projects.connector_secret(p.slug, c, f.key)) for f in (t.fields if t else ()) if f.secret}
    return {**asdict(c), "label": t.label if t else c.type, "source": t.source if t else "",
            "has_secret": secrets, "missing": connectors.missing(p, c)}


def register(app: FastAPI, h) -> None:  # noqa: C901 — a flat list of small endpoints
    # ── Connectors ────────────────────────────────────────────────────────────

    @app.get("/api/connectors/types")
    async def connector_types() -> list:
        from oapw.knowledge import connectors
        return connectors.describe()

    @app.get("/api/connectors")
    async def list_connectors() -> list:
        p = h.need_project()
        return [_conn_view(p, c) for c in p.connectors_of()]

    def _apply_secrets(p: projects.Project, conn: projects.ConnectorConfig, secrets: dict[str, str]) -> None:
        from oapw.knowledge import connectors
        secret_keys = {f.key for f in connectors.TYPES[conn.type].fields if f.secret}
        for key, value in (secrets or {}).items():
            if key in secret_keys and value is not None and value != "":
                projects.set_connector_secret(p.slug, conn.id, key, value)

    def _clean_settings(type_: str, settings: dict[str, Any]) -> dict[str, Any]:
        from oapw.knowledge import connectors
        out: dict[str, Any] = {}
        for f in connectors.TYPES[type_].fields:
            if f.secret or f.key not in settings:
                continue
            v = settings[f.key]
            if f.kind == "list":
                v = [x.strip() for x in (v.splitlines() if isinstance(v, str) else v) if str(x).strip()]
            elif f.kind == "bool":
                v = bool(v)
            else:
                v = str(v).strip()
            out[f.key] = v
        return out

    @app.post("/api/connectors")
    async def add_connector(body: dict = Body(...)) -> dict:
        from oapw.knowledge import connectors
        p = _materialize(h.need_project())
        type_ = body.get("type", "")
        if type_ not in connectors.TYPES:
            raise HTTPException(400, "Unknown connector type")
        ids = {c.id for c in p.knowledge.connectors}
        cid = type_ if type_ not in ids else next(f"{type_}-{n}" for n in range(2, 99) if f"{type_}-{n}" not in ids)
        conn = projects.ConnectorConfig(id=cid, type=type_, name=(body.get("name") or connectors.TYPES[type_].label).strip(),
                                        settings=_clean_settings(type_, body.get("settings") or {}))
        p.knowledge.connectors.append(conn)
        projects.save(p)
        _apply_secrets(p, conn, body.get("secrets") or {})
        projects.activate(p.slug)
        return _conn_view(projects.current(), conn)  # type: ignore[arg-type]

    @app.put("/api/connectors/{cid}")
    async def update_connector(cid: str, body: dict = Body(...)) -> dict:
        p = _materialize(h.need_project())
        conn = next((c for c in p.knowledge.connectors if c.id == cid), None)
        if conn is None:
            raise HTTPException(404)
        conn.name = (body.get("name") or conn.name).strip()
        conn.enabled = bool(body.get("enabled", conn.enabled))
        if "settings" in body:
            conn.settings = _clean_settings(conn.type, body["settings"])
        projects.save(p)
        _apply_secrets(p, conn, body.get("secrets") or {})
        projects.activate(p.slug)
        return _conn_view(projects.current(), conn)  # type: ignore[arg-type]

    @app.delete("/api/connectors/{cid}")
    async def delete_connector(cid: str) -> dict:
        from oapw.knowledge import connectors
        p = _materialize(h.need_project())
        conn = next((c for c in p.knowledge.connectors if c.id == cid), None)
        if conn is None:
            raise HTTPException(404)
        for f in connectors.TYPES.get(conn.type, connectors.TYPES["upload"]).fields:
            if f.secret:
                projects.set_connector_secret(p.slug, cid, f.key, "")
        p.knowledge.connectors = [c for c in p.knowledge.connectors if c.id != cid]
        projects.save(p)
        projects.activate(p.slug)
        return {"deleted": cid, "note": "Documents already imported stay in the knowledge base."}

    @app.post("/api/connectors/{cid}/test")
    async def test_connector(cid: str) -> dict:
        from oapw.knowledge import connectors
        p = h.need_project()
        conn = p.connector(cid)
        if conn is None:
            raise HTTPException(404)
        try:
            return {"ok": True, "message": await connectors.test(p, conn)}
        except Exception as exc:
            return {"ok": False, "message": connectors.redact(str(exc))[:400]}

    @app.get("/api/kb/rebuild")
    async def kb_rebuild_state() -> dict:
        from oapw.knowledge import rebuild
        return rebuild.status()

    @app.post("/api/kb/rebuild")
    async def kb_rebuild() -> dict:
        """Re-embed the knowledge base with Voyage AI and index the code again (a job with progress)."""
        p = h.need_project()
        h.no_jobs("kb-sync")
        from oapw.knowledge import connectors, rebuild
        from oapw.knowledge import service as kb
        from oapw.knowledge.embeddings import voyage_key
        if not voyage_key():
            raise HTTPException(400, "Save the Voyage AI key on the System page first.")
        code_ids = [c.id for c in p.connectors_of(enabled_only=True)
                    if connectors.TYPES.get(c.type) is not None and connectors.TYPES[c.type].source == "code"]

        async def work(log, cancel):
            return await rebuild.rebuild(log, cancel.is_set, code_ids,
                                         lambda ids, lg: kb.sync_connectors(ids, lg))

        return h.jobs.start("kb-sync", "Rebuild the knowledge base with Voyage AI", work).view()

    @app.post("/api/kb/legacy/delete")
    async def kb_legacy_delete() -> dict:
        from oapw.knowledge import rebuild
        try:
            gone = await asyncio.to_thread(rebuild.drop_legacy)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": gone, "message": "The old knowledge base was deleted." if gone else "Nothing to delete."}

    @app.post("/api/kb/sync")
    async def kb_sync(body: dict = Body(...)) -> dict:
        p = h.need_project()
        h.no_jobs("kb-sync")
        ids = body.get("connectors") or [c.id for c in p.connectors_of(enabled_only=True)]
        from oapw.knowledge import service as kb

        async def work(log, cancel):
            return await kb.sync_connectors(ids, log, full=bool(body.get("full")))

        return h.jobs.start("kb-sync", f"Sync {', '.join(ids)}", work).view()

    # ── Uploads and the explorer ──────────────────────────────────────────────

    @app.post("/api/kb/upload")
    async def kb_upload(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.knowledge import service as kb
        from oapw.knowledge.documents import MAX_BYTES, DocumentError
        try:
            data = base64.b64decode(body.get("data", ""), validate=True)
        except Exception as exc:
            raise HTTPException(400, "The file could not be read") from exc
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "File too large (25 MB max)")
        try:
            chunks = await kb.upload(body.get("name", "document"), data)
        except DocumentError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(503, f"Indexing failed (is Ollama running?): {exc}") from exc
        return {"name": body.get("name"), "chunks": chunks}

    @app.get("/api/kb/uploads")
    async def kb_uploads() -> list:
        h.need_project()
        from oapw.knowledge import service as kb
        return kb.uploads()

    @app.delete("/api/kb/uploads/{name}")
    async def kb_remove_upload(name: str) -> dict:
        h.need_project()
        from oapw.knowledge import service as kb
        if not kb.remove_upload(name):
            raise HTTPException(404)
        return {"deleted": name}

    @app.get("/api/kb/docs")
    async def kb_docs(source: str = "", contains: str = "", offset: int = 0, limit: int = 25) -> dict:
        h.need_project()
        from oapw.knowledge import service as kb
        return await asyncio.to_thread(kb.browse, source, contains, max(0, offset), min(max(limit, 1), 100))

    @app.get("/api/kb/doc/{doc_id:path}")
    async def kb_doc(doc_id: str) -> dict:
        h.need_project()
        from oapw.knowledge import service as kb
        d = await asyncio.to_thread(kb.document, doc_id)
        if d is None:
            raise HTTPException(404)
        return d

    @app.delete("/api/kb/doc/{doc_id:path}")
    async def kb_delete(doc_id: str) -> dict:
        h.need_project()
        from oapw.knowledge import service as kb
        if not await asyncio.to_thread(kb.delete, doc_id):
            raise HTTPException(404)
        return {"deleted": doc_id}

    # ── Stories ───────────────────────────────────────────────────────────────

    @app.get("/api/stories")
    async def stories(jql: str = "") -> dict:
        p = h.need_project()
        from oapw.team import stories as st
        try:
            return {"jql": jql or p.stories.jql, "stories": await st.search(jql or None),
                    "settings": asdict(p.stories)}
        except st.StoriesError as exc:
            raise HTTPException(409, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Jira search failed: {exc}") from exc

    @app.post("/api/stories/test")
    async def stories_test(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import stories as st
        from oapw.team.envs import EnvError
        keys = [k for k in body.get("keys", []) if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", k)]
        if not keys:
            raise HTTPException(400, "Pick at least one story")
        try:
            created = await st.test_stories(keys, body.get("env", ""), body.get("types") or [])
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from exc
        h.start_dispatch(loop=False, headless=not body.get("show_browser"))
        return {"tasks": created}

    @app.put("/api/stories/settings")
    async def stories_settings(body: dict = Body(...)) -> dict:
        p = h.need_project()
        h.no_jobs()
        allowed = projects.StoriesConfig.__dataclass_fields__
        p.stories = projects.StoriesConfig(**{k: v for k, v in body.items() if k in allowed})
        projects.save(p)
        projects.activate(p.slug)
        return asdict(p.stories)

    # ── Regression suite ──────────────────────────────────────────────────────

    @app.get("/api/suite")
    async def suite_list() -> list:
        h.need_project()
        from oapw.team import automation, suite
        done = automation.automated()
        return [{**asdict(c), "automation": done.get(c.id)} for c in suite.list_cases()]

    @app.post("/api/suite")
    async def suite_add(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import suite
        try:
            return asdict(suite.add_from_item(body.get("item_id", "").upper(), body.get("tags", "")))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/suite/{case_id}/quarantine")
    async def suite_quarantine(case_id: str, body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import suite
        suite.set_quarantine(case_id, bool(body.get("on")))
        return {"ok": True}

    @app.delete("/api/suite/{case_id}")
    async def suite_remove(case_id: str) -> dict:
        h.need_project()
        from oapw.team import suite
        suite.remove(case_id)
        return {"deleted": case_id}

    @app.post("/api/suite/run")
    async def suite_run(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team.envs import EnvError
        from oapw.team.service import create_task
        since = int(body.get("since_days") or 0)
        title = f"Regression: cases affected in the last {since} day(s)" if since else "Regression: full suite"
        try:
            task = create_task(title, body.get("env", ""), ["regression"], {"since_days": since})
        except (EnvError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        h.start_dispatch(loop=False, headless=not body.get("show_browser"))
        return {"task": task.__dict__}

    # ── Schedules ─────────────────────────────────────────────────────────────

    @app.get("/api/schedules")
    async def schedules_list() -> list:
        h.need_project()
        from oapw.team import schedules
        return [asdict(s) for s in schedules.list_schedules()]

    @app.post("/api/schedules")
    async def schedules_save(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import schedules
        from oapw.team.envs import EnvError
        try:
            return asdict(schedules.save(body))
        except (ValueError, EnvError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/api/schedules/{sid}")
    async def schedules_delete(sid: str) -> dict:
        h.need_project()
        from oapw.team import schedules
        schedules.delete(sid)
        return {"deleted": sid}

    # ── Insights and Ask ──────────────────────────────────────────────────────

    @app.get("/api/insights")
    async def insights(days: int = 30) -> dict:
        h.need_project()
        from oapw.team import insights as ins
        return {"metrics": await asyncio.to_thread(ins.metrics, days),
                "readiness": await asyncio.to_thread(ins.readiness, 7),
                "traceability": await asyncio.to_thread(ins.traceability)}

    # ── Dashboard panels (R2) — each loads on its own; none touches the KB index ──

    @app.get("/api/dashboard/decisions")
    async def dashboard_decisions() -> dict:
        h.need_project()
        from oapw.team import dashboard
        return await asyncio.to_thread(dashboard.decisions)

    @app.get("/api/dashboard/outcomes")
    async def dashboard_outcomes() -> dict:
        h.need_project()
        from oapw.team import dashboard
        return {"rows": await asyncio.to_thread(dashboard.latest_outcomes)}

    @app.get("/api/dashboard/defects")
    async def dashboard_defects() -> dict:
        h.need_project()
        from oapw.team import dashboard
        return await asyncio.to_thread(dashboard.defect_summary)

    @app.get("/api/dashboard/kb")
    async def dashboard_kb() -> dict:
        h.need_project()
        from oapw.team import dashboard
        return await asyncio.to_thread(dashboard.kb_health)

    # ── Defect register (R4) — every defect, across its lifecycle ─────────────

    @app.get("/api/defects")
    async def defects_register() -> dict:
        h.need_project()
        from oapw.team import defects
        return await asyncio.to_thread(defects.register)

    @app.post("/api/defects/external")
    async def defects_add_external(body: dict = Body(...)) -> dict:
        """Record a defect filed outside the app (by hand, or on another board)."""
        h.need_project()
        from oapw.team import defects
        try:
            return await asyncio.to_thread(defects.add_external, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/defects/{entry_id}/status")
    async def defects_set_status(entry_id: str, body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import defects
        try:
            return await asyncio.to_thread(defects.set_status, entry_id, body.get("status") or "")
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ── Run outcomes (R5) — the owner's word on what a run concluded ─────────

    @app.post("/api/tasks/{task_id}/outcome")
    async def task_set_outcome(task_id: str, body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import outcomes
        wanted = (body.get("outcome") or "").strip()
        try:
            if wanted:   # set (or correct) the outcome — provenance: manual
                return await asyncio.to_thread(outcomes.set_manual, task_id.upper(), wanted)
            # empty = hand it back to the record: drop a manual outcome, if any
            return await asyncio.to_thread(outcomes.clear_manual, task_id.upper())
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/ask")
    async def ask(body: dict = Body(...)) -> dict:
        """Enqueue a question for the Ask bridge (answered externally by Muse).

        No model is called here: the question lands in the ask_questions table
        as ``pending`` and the Ask page polls until an answerer writes the
        answer back. See oapw.team.ask_queue and scripts/muse/ask_bridge.py.
        """
        p = h.need_project()
        q = (body.get("question") or "").strip()
        if not q:
            raise HTTPException(400, "Ask a question")
        from oapw.team import ask_queue
        return await asyncio.to_thread(ask_queue.enqueue, p.slug, q, body.get("source") or None)

    @app.get("/api/ask")
    async def ask_list() -> dict:
        p = h.need_project()
        from oapw.team import ask_queue
        return {"questions": await asyncio.to_thread(ask_queue.list_questions, p.slug)}

    @app.get("/api/ask/{qid}")
    async def ask_detail(qid: str) -> dict:
        p = h.need_project()
        from oapw.team import ask_queue
        row = await asyncio.to_thread(ask_queue.get_question, qid)
        if row is None or row["project"] != p.slug:
            raise HTTPException(404, "No such question")
        return row

    # ── Database page: read-only SQL on the project's test databases (oapw.team.dbquery) ──

    @app.get("/api/db/status")
    async def db_status() -> dict:
        h.need_project()
        from oapw.team import dbquery
        return await asyncio.to_thread(dbquery.status)

    @app.post("/api/db/query")
    async def db_query(body: dict = Body(...)) -> dict:
        h.need_project()
        from oapw.team import dbquery
        try:
            return await asyncio.to_thread(
                dbquery.run_query, body.get("env") or "", body.get("database") or "",
                body.get("sql") or "")
        except dbquery.SsoExpiredError as exc:
            raise HTTPException(401, str(exc)) from exc
        except (ValueError, dbquery.DbError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/db/sso/start")
    async def db_sso_start() -> dict:
        h.need_project()
        from oapw.team import dbquery
        try:
            return await asyncio.to_thread(dbquery.sso_login_start)
        except dbquery.DbError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/db/sso/status")
    async def db_sso_status() -> dict:
        h.need_project()
        from oapw.team import dbquery
        return await asyncio.to_thread(dbquery.sso_login_status)

    @app.post("/api/item/{item_id}/requeue")
    async def requeue(item_id: str) -> dict:
        """Run a finished, failed or blocked work item again (e.g. after fixing test data)."""
        h.need_project()
        from oapw.team import board
        item = board.get_item(item_id.upper())
        if item is None or item.stage not in ("done", "failed", "blocked"):
            raise HTTPException(400, "Only finished items can be run again")
        board.move(item.id, "queued", "owner", "re-run requested from the web page", attempts=0, verdict="")
        h.start_dispatch(loop=False)
        return {"queued": item.id}


def register_system(app: FastAPI, h, port: int, workdir) -> None:
    """The System page: Ollama, models, browsers, the app icon and starting at login."""
    from oapw.web import system

    def _refresh_health() -> None:
        from oapw.web import app as appmod
        appmod._OLLAMA_CACHE.update(at=0.0, value=None)

    @app.get("/api/system")
    async def system_state() -> dict:
        from oapw.core import model_router
        from oapw.core.ollama_client import get_ollama_client
        from oapw.knowledge import rebuild
        from oapw.llm import registry, usage
        needed = system.ollama_needed()
        up = await asyncio.to_thread(system.OLLAMA.is_up) if needed else False
        return {
            "ollama": {"up": up, "installed": bool(system.OLLAMA.binary()), "started_here": system.OLLAMA.started_here,
                       "url": system.OLLAMA.url(), "needed": needed},
            "providers": registry.overview(),
            "usage": {"month": usage.totals(), "budgets": usage.budgets()},
            "knowledge": rebuild.status(),
            "max_cases": system.max_cases(),
            "models": await asyncio.to_thread(system.models_state) if up else
                      [{**m, "installed": False, "size_gb": 0} for m in system.required_models()],
            "settings": system.settings(),
            "router": model_router.overview(),
            "loaded": await get_ollama_client().loaded_models() if up else [],
            "macos": system.is_macos(),
            "login_item": system.login_item_enabled(),
            "app_bundle": str(system.app_bundle_path()) if system.app_bundle_path().exists() else "",
            "server": {"url": f"http://127.0.0.1:{port}/", "workdir": str(workdir), "pid": os.getpid()},
            "scheduler": any(j.kind == "scheduler" for j in h.jobs.running()),
            "jobs": [j.view(with_log=False) for j in h.jobs.running() if j.kind in ("model-pull", "browsers", "system")],
        }

    @app.post("/api/system/ollama")
    async def system_ollama(body: dict = Body(...)) -> dict:
        action = body.get("action")
        if action == "start":
            result = await asyncio.to_thread(system.OLLAMA.start)
        elif action == "stop":
            result = await asyncio.to_thread(system.OLLAMA.stop)
        else:
            raise HTTPException(400, "action must be start or stop")
        _refresh_health()
        return result

    @app.post("/api/system/settings")
    async def system_settings(body: dict = Body(...)) -> dict:
        try:
            saved = system.save_settings(**body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if {"models", "intent_tiers"} & set(body):
            from oapw.team import llm as team_llm
            team_llm.forget_models()          # pick up the new models on the next call
            _refresh_health()
        return saved

    # ── Model provider, keys, budgets ─────────────────────────────────────────

    def _provider_changed() -> None:
        from oapw.llm import registry
        from oapw.team import llm as team_llm
        registry.reset()
        team_llm.forget_models()
        _refresh_health()

    @app.post("/api/system/provider")
    async def system_provider(body: dict = Body(...)) -> dict:
        """Choose the provider every agent uses, and/or save a provider's settings (never its secret)."""
        changes: dict = {}
        if body.get("provider"):
            changes["provider"] = body["provider"]
        if isinstance(body.get("settings"), dict) and body.get("name"):
            changes["providers"] = {body["name"]: body["settings"]}
        try:
            system.save_settings(**changes)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _provider_changed()
        from oapw.llm import registry
        return registry.overview()

    @app.post("/api/system/secret")
    async def system_secret(body: dict = Body(...)) -> dict:
        """Store a provider key or token (or the Voyage AI key) in the OS keyring. Never echoed back."""
        from oapw.knowledge import embeddings
        from oapw.llm import registry
        from oapw.project.secrets import SecretBackendError
        name, value = str(body.get("name") or ""), str(body.get("value") or "")
        if len(value) > 4000 or any(c in value for c in "\r\n"):
            raise HTTPException(400, "paste the key on one line")
        try:
            if name == "voyage":
                await asyncio.to_thread(embeddings.set_voyage_key, value)
                embeddings.reset_embedding_service()
            else:
                await asyncio.to_thread(registry.set_secret, name, value)
        except SecretBackendError as exc:  # hosted: the key comes from the host's secret store
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _provider_changed()
        return {"ok": True, "saved": bool(value.strip()), "message": "Saved in the keyring" if value.strip()
                else "Removed from the keyring"}

    @app.post("/api/system/provider/test")
    async def system_provider_test(body: dict = Body(...)) -> dict:
        """One tiny request to the provider's strong model (costs a fraction of a cent on cloud providers)."""
        from oapw.core import model_router
        from oapw.llm import registry
        name = body.get("name") or registry.current()
        if name not in registry.PROVIDERS:
            raise HTTPException(400, "unknown provider")
        registry.reset()
        model = registry.tier_models_for(name).get("strong", "") if name != "ollama" else \
            model_router.tier_models()["strong"]
        try:
            message = await registry.get(name).check(model)
            return {"ok": True, "message": message}
        except Exception as exc:
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"[:400]}

    @app.post("/api/system/voyage/test")
    async def system_voyage_test() -> dict:
        from oapw.knowledge import embeddings
        embeddings.reset_embedding_service()
        try:
            vector = await embeddings.get_voyage().embed_query("connection test", "text")
            return {"ok": True, "message": f"Voyage AI answered ({len(vector)} dimensions)"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)[:300]}

    @app.get("/api/usage")
    async def usage_totals(task: str = "") -> dict:
        from oapw.llm import usage
        return {"month": usage.totals(), "task": usage.totals(task=task) if task else None,
                "budgets": usage.budgets()}

    @app.post("/api/system/models/unload")
    async def system_unload() -> dict:
        """Free the memory now: unload every chat model (the next call loads what it needs)."""
        from oapw.core import ollama_client
        gone = await ollama_client.get_ollama_client().unload_chat_models()
        ollama_client._LAST_MODEL = None
        return {"unloaded": gone}

    @app.post("/api/system/models/pull")
    async def system_pull(body: dict = Body(...)) -> dict:
        name = (body.get("name") or "").strip()
        if name not in {m["name"] for m in system.required_models()}:
            raise HTTPException(400, "Only the models this app uses can be downloaded here.")
        if not await asyncio.to_thread(system.OLLAMA.is_up):
            raise HTTPException(409, "Start Ollama first.")
        if any(j.kind == "model-pull" and j.title.endswith(name) for j in h.jobs.running()):
            raise HTTPException(409, f"{name} is already downloading.")

        async def work(log, cancel):
            result = await system.pull_model(name, log, cancel.is_set)
            from oapw.team import llm as team_llm
            team_llm.forget_models()          # the router may now use the new model
            _refresh_health()
            return result

        return h.jobs.start("model-pull", f"Download {name}", work).view()

    @app.post("/api/system/browsers")
    async def system_browsers(body: dict = Body(...)) -> dict:
        engines = [e for e in body.get("engines", ["firefox", "webkit"]) if e in ("chromium", "firefox", "webkit")]
        if not engines:
            raise HTTPException(400, "Pick chromium, firefox or webkit.")
        if any(j.kind == "browsers" for j in h.jobs.running()):
            raise HTTPException(409, "Browsers are already being installed.")

        async def work(log, cancel):
            return await system.install_browsers(engines, log)

        return h.jobs.start("browsers", f"Install {', '.join(engines)}", work).view()

    @app.post("/api/system/login-item")
    async def system_login_item(body: dict = Body(...)) -> dict:
        return await asyncio.to_thread(system.set_login_item, bool(body.get("on")), port, workdir)

    @app.post("/api/system/app")
    async def system_app() -> dict:
        return await asyncio.to_thread(system.create_app_bundle, port, workdir)


def start_scheduler(h) -> None:
    """Every 30 s: create due scheduled runs; every 10 min: the story watcher. Then dispatch them."""
    if any(j.kind == "scheduler" for j in h.jobs.running()):
        return

    async def work(log, cancel):
        from oapw.team.store import stop_file
        n = 0
        while not cancel.is_set():
            try:
                if projects.current() is not None and not stop_file().exists():
                    from oapw.team import schedules
                    created = schedules.tick()
                    if n % 20 == 0:
                        from oapw.team import stories
                        created += await stories.watch_tick(log)
                        for tick in (stories.review_tick, stories.retest_tick):
                            try:
                                created += await tick(log)
                            except Exception as exc:
                                log(f"{tick.__name__}: {type(exc).__name__}: {exc}")
                    if n % 4 == 0:
                        from oapw.team import deploys
                        created += await deploys.tick(log)
                    from oapw.team import digest
                    digest.tick(log)
                    if created:
                        log(f"created {', '.join(created)}")
                        h.start_dispatch(loop=False)
            except Exception as exc:
                log(f"scheduler: {type(exc).__name__}: {exc}")
            n += 1
            for _ in range(30):
                if cancel.is_set():
                    return None
                await asyncio.sleep(1)
        return None

    h.jobs.start("scheduler", "Scheduler (schedules + story watcher)", work)
