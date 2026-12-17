"""Share a project with a teammate: export it as one .zip, import it on their machine.

The bundle holds the project's set-up and what the team learned, never a secret:

    manifest.json            format, version, what is included
    project.toml             environments, URLs, roles, test users (names only), connectors (no tokens),
                             test-data recipes, digest settings
    suite.json               the regression suite
    schedules.json           recurring runs
    lessons.json             the owner's decisions the judge model learns from
    knowledge/learned.jsonl  approved, learned knowledge (always)
    knowledge/all.jsonl      the whole knowledge base (optional; large — it can be re-synced instead)
    uploads/                 documents uploaded to the knowledge base

Passwords and API tokens live in the OS keyring and are not exported: the teammate enters their own
on Users & roles and Connections. Test runs and evidence stay on the machine that made them.

Imports are quarantined: a bundle is untrusted input (it can point environments at production,
loosen write permissions, aim connectors elsewhere, plant instruction-like knowledge and register
auto-running schedules), so importing shows a security diff and activates nothing trust-relevant
until the owner confirms each category — network destinations, write permissions, schedules and
knowledge. Imported knowledge is stored as untrusted data with its bundle provenance recorded.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import re
import tomllib
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import tomli_w

FORMAT = "qa-agent-team-bundle"
VERSION = 1
MAX_MEMBER = 200 * 1024 * 1024
MAX_TOTAL = 1_000_000_000          # total uncompressed size
MAX_MEMBERS = 2000
MAX_RATIO = 100                    # compression ratio cap (zip-bomb guard)
MAX_DOC_TEXT = 1_000_000           # per knowledge document
MAX_DOCS = 200_000
MAX_SUITE = 5000
MAX_SCHEDULES = 200
MAX_LESSONS = 5000
MAX_UPLOADS = 500
MAX_UPLOAD_SIZE = 100 * 1024 * 1024
CATEGORIES = ("network", "write_permissions", "schedules", "knowledge")


class BundleError(ValueError):
    pass


def _docs(where: dict | None) -> list[dict[str, Any]]:
    from oapw.knowledge.vector_store import get_knowledge_store
    col = get_knowledge_store()._get_collection()
    out, offset = [], 0
    while True:
        kwargs: dict[str, Any] = {"include": ["documents", "metadatas"], "limit": 2000, "offset": offset}
        if where:
            kwargs["where"] = where
        got = col.get(**kwargs)
        ids = got.get("ids") or []
        if not ids:
            break
        out += [{"id": i, "text": d or "", "metadata": m or {}} for i, d, m in zip(ids, got["documents"], got["metadatas"], strict=False)]
        offset += len(ids)
    return out


def export(project, full_kb: bool = False) -> bytes:
    """The bundle for the active project (must be the active one: it reads its knowledge base)."""
    from oapw.knowledge.connectors import uploads_dir
    from oapw.team import lessons, schedules, suite
    d = project.to_dict()
    d.pop("data_dir", None)
    # Personal sign-in names of the person exporting stay behind: the teammate uses their own.
    for c in (d.get("knowledge") or {}).get("connectors", []):
        for key in ("email", "username"):
            (c.get("settings") or {}).pop(key, None)
    for key in ("atlassian_email", "bitbucket_username"):
        (d.get("knowledge") or {}).pop(key, None)
    (d.get("notify") or {}).pop("smtp_user", None)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        learned = _docs({"source": "learned"})
        everything = _docs(None) if full_kb else []
        z.writestr("manifest.json", json.dumps({
            "format": FORMAT, "version": VERSION, "slug": project.slug, "name": project.name,
            "includes": {"learned": len(learned), "knowledge": len(everything), "full_kb": full_kb}}, indent=1))
        z.writestr("project.toml", tomli_w.dumps(d))
        z.writestr("suite.json", json.dumps([{"title": c.title, "type": c.type, "case": c.case, "tags": c.tags,
                                              "quarantined": c.quarantined} for c in suite.list_cases()], indent=1))
        z.writestr("schedules.json", json.dumps([{k: v for k, v in s.__dict__.items() if k not in ("id", "last_run")}
                                                 for s in schedules.list_schedules()], indent=1))
        z.writestr("lessons.json", json.dumps([{k: v for k, v in x.items() if k != "id"} for x in lessons.list_all(5000)],
                                              indent=1))
        z.writestr("knowledge/learned.jsonl", "\n".join(json.dumps(x) for x in learned))
        if full_kb:
            z.writestr("knowledge/all.jsonl", "\n".join(json.dumps(x) for x in everything))
        for f in sorted(uploads_dir().iterdir()):
            if f.is_file():
                z.write(f, f"uploads/{f.name}")
    return buf.getvalue()


def read_manifest(data: bytes) -> dict[str, Any]:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise BundleError("This is not a QA Agent Team bundle (.zip).") from exc
    infos = z.infolist()
    if len(infos) > MAX_MEMBERS:
        raise BundleError(f"The bundle has {len(infos)} files (limit {MAX_MEMBERS}).")
    names = [i.filename for i in infos]
    if len(set(names)) != len(names):
        raise BundleError("The bundle contains duplicate file names.")
    total = 0
    for info in infos:
        name = info.filename
        if (name.startswith(("/", "\\")) or ".." in Path(name).parts or re.match(r"^[a-zA-Z]:", name)
                or info.file_size > MAX_MEMBER):
            raise BundleError(f"Refusing an unsafe file in the bundle: {name}")
        total += info.file_size
        if total > MAX_TOTAL:
            raise BundleError("The bundle is too large when unpacked.")
        if info.file_size > 10 * 1024 * 1024 and info.file_size > MAX_RATIO * max(1, info.compress_size):
            raise BundleError(f"Refusing a suspiciously compressed file in the bundle: {name}")
    try:
        manifest = json.loads(z.read("manifest.json"))
    except (KeyError, ValueError) as exc:
        raise BundleError("The bundle has no manifest.") from exc
    if manifest.get("format") != FORMAT:
        raise BundleError("This is not a QA Agent Team bundle.")
    if not isinstance(manifest.get("version"), int) or manifest["version"] > VERSION:
        raise BundleError("This bundle was made by a newer version of the app.")
    if "project.toml" not in names:
        raise BundleError("The bundle has no project settings.")
    return manifest


def _member_json(z: zipfile.ZipFile, name: str, default: Any) -> Any:
    if name not in z.namelist():
        return default
    try:
        return json.loads(z.read(name))
    except ValueError as exc:
        raise BundleError(f"The bundle's {name} is not valid JSON.") from exc


def _parse_project(z: zipfile.ZipFile) -> dict[str, Any]:
    try:
        return tomllib.loads(z.read("project.toml").decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BundleError("The bundle's project settings are not valid TOML.") from exc


def _urls_in(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str) and re.match(r"https?://", value):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            out += _urls_in(v)
    elif isinstance(value, list):
        for v in value:
            out += _urls_in(v)
    return out


def _validate_kb(z: zipfile.ZipFile) -> tuple[list[dict[str, Any]], int, int]:
    """(accepted docs, skipped oversized, skipped duplicates). Malformed entries reject the bundle."""
    docs: list[dict[str, Any]] = []
    seen: set[str] = set()
    oversized = duplicates = 0
    for name in ("knowledge/learned.jsonl", "knowledge/all.jsonl"):
        if name not in z.namelist():
            continue
        try:
            lines = z.read(name).decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise BundleError(f"The bundle's {name} is not UTF-8 text.") from exc
        for line in lines:
            if not line.strip():
                continue
            try:
                doc = json.loads(line)
            except ValueError as exc:
                raise BundleError(f"The bundle's {name} contains a malformed entry.") from exc
            if (not isinstance(doc, dict) or not isinstance(doc.get("id"), str)
                    or not 1 <= len(doc["id"]) <= 200 or not isinstance(doc.get("text"), str)
                    or not isinstance(doc.get("metadata") or {}, dict)):
                raise BundleError(f"The bundle's {name} contains a malformed entry.")
            if len(doc["text"]) > MAX_DOC_TEXT:
                oversized += 1
                continue
            if doc["id"] in seen:
                duplicates += 1
                continue
            seen.add(doc["id"])
            docs.append(doc)
            if len(docs) > MAX_DOCS:
                raise BundleError(f"The bundle holds more than {MAX_DOCS} knowledge documents.")
    return docs, oversized, duplicates


def security_diff(data: bytes) -> dict[str, Any]:
    """What importing this bundle would trust: destinations, permissions, automation, knowledge.

    Raises BundleError for anything malformed — a bundle is validated in full before any of it
    touches local state.
    """
    from oapw.project.profile import PRODUCTION_NAMES
    manifest = read_manifest(data)
    z = zipfile.ZipFile(io.BytesIO(data))
    d = _parse_project(z)
    suite = _member_json(z, "suite.json", [])
    schedules = _member_json(z, "schedules.json", [])
    lessons = _member_json(z, "lessons.json", [])
    for label, value, cap in (("suite", suite, MAX_SUITE), ("schedules", schedules, MAX_SCHEDULES),
                              ("lessons", lessons, MAX_LESSONS)):
        if not isinstance(value, list) or len(value) > cap:
            raise BundleError(f"The bundle's {label} list is malformed or too large.")
    uploads = [i for i in z.infolist() if i.filename.startswith("uploads/") and not i.is_dir()]
    if len(uploads) > MAX_UPLOADS:
        raise BundleError(f"The bundle holds more than {MAX_UPLOADS} uploads.")
    docs, oversized, duplicates = _validate_kb(z)

    envs = d.get("environments") or {}
    prod_suffixes = [str(s).lower() for s in d.get("production_hosts") or []]
    network_items: list[str] = []
    network_flags: list[str] = []
    for name, env in envs.items():
        mode = env.get("mode", "full")
        for key, url in (env.get("services") or {}).items():
            network_items.append(f"environment {name} ({mode}) service {key}: {url}")
            host = (urlparse(url).hostname or "").lower()
            if mode != "denied" and any(host == s or host.endswith("." + s) for s in prod_suffixes):
                network_flags.append(f"environment {name} points at production host {host} with mode '{mode}'")
            if url.startswith("http://"):
                network_flags.append(f"environment {name} service {key} uses plain HTTP: {url}")
        if name.lower() in PRODUCTION_NAMES and mode != "denied":
            network_flags.append(f"environment {name} is production-named but its mode is '{mode}', not 'denied'")
        for label, url in (("login URL", env.get("login_url")), ("version URL", env.get("version_url")),
                           ("OpenAPI URL", env.get("openapi_url"))):
            if url:
                network_items.append(f"environment {name} {label}: {url}")
        logs = env.get("logs") or {}
        if logs.get("url"):
            network_items.append(f"environment {name} log source: {logs['url']}")
    for conn in (d.get("knowledge") or {}).get("connectors") or []:
        for url in _urls_in(conn.get("settings") or {}):
            network_items.append(f"connector {conn.get('id')} ({conn.get('type')}): {url}")
            if url.startswith("http://"):
                network_flags.append(f"connector {conn.get('id')} uses a plain-HTTP destination: {url}")
    for label, url in (("automation repository", (d.get("automation") or {}).get("repo_url")),
                       ("automation API", (d.get("automation") or {}).get("api_url")),
                       ("test mailbox", (d.get("mailbox") or {}).get("url"))):
        if url:
            network_items.append(f"{label}: {url}")
    if (d.get("notify") or {}).get("smtp_host"):
        network_items.append(f"digest SMTP host: {d['notify']['smtp_host']}")

    write_items: list[str] = []
    write_flags: list[str] = []
    for name, env in envs.items():
        mode = env.get("mode", "full")
        write_items.append(f"environment {name}: mode '{mode}'")
        if mode == "full":
            write_flags.append(f"environment {name} allows writes (mode 'full')")
        for pattern in env.get("allow_write_paths") or []:
            write_items.append(f"environment {name} write-allowlist path: {pattern}")
            _check_regex(pattern, write_flags, f"environment {name} write-allowlist path")
    for host in d.get("extra_write_hosts") or []:
        write_items.append(f"extra write host: {host}")
        write_flags.append(f"writes may go to extra host {host}")
    for host in d.get("login_hosts") or []:
        write_items.append(f"pinned sign-in host: {host}")
    for pattern in d.get("login_paths") or []:
        write_items.append(f"login-path regex: {pattern}")
        _check_regex(pattern, write_flags, "login-path regex")

    schedule_items: list[str] = []
    schedule_flags: list[str] = []
    for s in schedules:
        if not isinstance(s, dict):
            raise BundleError("The bundle's schedules list is malformed.")
        state = "enabled" if s.get("enabled", True) else "disabled"
        schedule_items.append(f"schedule '{s.get('name', s.get('kind', '?'))}' on {s.get('env', '?')} ({state})")
        if s.get("enabled", True):
            schedule_flags.append(f"schedule '{s.get('name', '?')}' would run automatically")
    stories = d.get("stories") or {}
    if stories.get("auto_test"):
        schedule_flags.append("stories would be tested automatically when they reach a watched status")
    for name, env in envs.items():
        if env.get("deploy_watch"):
            schedule_flags.append(f"environment {name} has the deploy watcher on (tests new builds unasked)")
    for recipe in d.get("test_data") or []:
        if recipe.get("auto"):
            schedule_flags.append(f"test-data recipe '{recipe.get('name', '?')}' runs automatically")

    knowledge_items = [f"{len(docs)} knowledge document(s) (stored as untrusted data with bundle provenance)",
                       f"{len(suite)} regression case(s)", f"{len(lessons)} lesson(s)",
                       f"{len(uploads)} uploaded file(s)"]
    knowledge_flags: list[str] = []
    if lessons:
        knowledge_flags.append("lessons shape future verdicts; they stay held until you confirm the knowledge")
    if oversized:
        knowledge_flags.append(f"{oversized} oversized knowledge document(s) will be skipped")
    if duplicates:
        knowledge_flags.append(f"{duplicates} duplicate knowledge document(s) will be skipped")

    return {
        "slug": manifest.get("slug", ""), "name": manifest.get("name", ""),
        "sha256": hashlib.sha256(data).hexdigest(),
        "counts": {"suite": len(suite), "schedules": len(schedules), "lessons": len(lessons),
                   "knowledge": len(docs), "uploads": len(uploads),
                   "skipped_oversized": oversized, "skipped_duplicates": duplicates},
        "categories": {
            "network": {"items": network_items, "flags": network_flags},
            "write_permissions": {"items": write_items, "flags": write_flags},
            "schedules": {"items": schedule_items, "flags": schedule_flags},
            "knowledge": {"items": knowledge_items, "flags": knowledge_flags},
        },
    }


def _check_regex(pattern: Any, flags: list[str], label: str) -> None:
    if not isinstance(pattern, str):
        raise BundleError(f"The bundle's {label} is malformed.")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise BundleError(f"The bundle's {label} '{pattern}' is not a valid pattern.") from exc
    if any(compiled.search(p) for p in ("/account/delete", "/admin/users", "/anything-at-all")):
        flags.append(f"{label} '{pattern}' matches non-sign-in paths and will be ignored by the policy")


# ── Quarantine state ──────────────────────────────────────────────────────────

def _quarantine_path(slug: str) -> Path:
    from oapw.project.profile import home
    return home() / "projects" / slug / "quarantine.json"


def quarantine_state(slug: str) -> dict[str, Any] | None:
    """The bundle-quarantine record for a project, or None when it was not bundle-imported."""
    path = _quarantine_path(slug)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"confirmed": [], "diff": {}, "held": {}}


def is_quarantined(slug: str, category: str | None = None) -> bool:
    state = quarantine_state(slug)
    if state is None:
        return False
    confirmed = set(state.get("confirmed") or [])
    if category is not None:
        return category not in confirmed
    return not set(CATEGORIES) <= confirmed


def assert_category_confirmed(slug: str, category: str) -> None:
    if is_quarantined(slug, category):
        raise BundleError(f"Project '{slug}' was imported from a bundle and is quarantined: "
                          f"confirm its {category.replace('_', ' ')} before using it.")


def confirm_quarantine(slug: str, categories: Iterable[str], log=print) -> dict[str, Any]:
    """Confirm quarantine categories; held automation and lessons take effect only now."""
    from oapw import project as projects
    state = quarantine_state(slug)
    if state is None:
        raise BundleError(f"Project '{slug}' is not quarantined.")
    confirmed = set(state.get("confirmed") or [])
    newly = {c for c in categories if c in CATEGORIES} - confirmed
    confirmed |= newly
    held = state.get("held") or {}
    if "knowledge" in newly and held.get("lessons"):
        from oapw.team import lessons
        projects.activate(slug)
        for x in held["lessons"]:
            lessons.add(x["kind"], x["criterion"], x["verdict"], x.get("observed", ""), x.get("note", ""),
                        x.get("source", ""))
        log(f"{len(held['lessons'])} held lesson(s) activated.")
        held["lessons"] = []
    if "schedules" in newly:
        project = projects.get(slug)
        if held.get("stories_auto_test"):
            project.stories.auto_test = True
        for env_name in held.get("deploy_watch") or []:
            if env_name in project.environments:
                project.environments[env_name].deploy_watch = True
        for recipe in project.test_data:
            if recipe.name in (held.get("recipes_auto") or []):
                recipe.auto = True
        projects.save(project)
        if held.get("schedules_enabled"):
            projects.activate(slug)
            from oapw.team import schedules
            for s in schedules.list_schedules():
                if s.name in held["schedules_enabled"]:
                    schedules.save({"id": s.id, "name": s.name, "kind": s.kind, "env": s.env, "title": s.title,
                                    "types": s.types, "every_minutes": s.every_minutes, "daily_at": s.daily_at,
                                    "weekdays_only": s.weekdays_only, "enabled": True})
            log(f"{len(held['schedules_enabled'])} held schedule(s) enabled.")
        held["schedules_enabled"] = []
    state["confirmed"] = sorted(confirmed)
    state["held"] = held
    if set(CATEGORIES) <= confirmed:
        state["confirmed_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        log(f"Project '{slug}' is fully confirmed and out of quarantine.")
    _quarantine_path(slug).write_text(json.dumps(state, indent=1), encoding="utf-8")
    return state


async def import_bundle(data: bytes, slug: str, log=print, confirm: Iterable[str] | None = None) -> str:
    """Create a new project from a bundle, quarantined until the owner confirms each category.

    The bundle is validated in full (security_diff) before anything is created. Schedules and
    other automation arrive disabled, lessons stay held, and test runs refuse to start until the
    network destinations and write permissions are confirmed (see confirm_quarantine).
    """
    from oapw import project as projects
    from oapw.knowledge.connectors import uploads_dir
    from oapw.knowledge.vector_store import get_knowledge_store
    from oapw.team import schedules, suite
    diff = security_diff(data)
    manifest = read_manifest(data)
    slug = (slug or manifest.get("slug") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", slug):
        raise BundleError("Project id: lower-case letters, digits and dashes only.")
    if any(p.slug == slug for p in projects.list_projects()):
        raise BundleError(f"A project '{slug}' already exists here: choose another id.")
    z = zipfile.ZipFile(io.BytesIO(data))
    d = _parse_project(z)
    d.pop("data_dir", None)
    try:
        p = projects.Project.from_dict(slug, d)
        p.validate()
    except Exception as exc:
        raise BundleError(f"The bundle's project settings are invalid: {exc}") from exc

    held: dict[str, Any] = {"lessons": [], "schedules_enabled": [], "stories_auto_test": False,
                            "deploy_watch": [], "recipes_auto": []}
    if p.stories.auto_test:
        held["stories_auto_test"] = True
        p.stories.auto_test = False
    for env in p.environments.values():
        if env.deploy_watch:
            held["deploy_watch"].append(env.name)
            env.deploy_watch = False
    for recipe in p.test_data:
        if recipe.auto:
            held["recipes_auto"].append(recipe.name)
            recipe.auto = False
    projects.save(p)
    projects.activate(slug)
    log(f"Project '{p.name}' created as {slug} and made active (quarantined).")
    for category, info in diff["categories"].items():
        for flag in info["flags"]:
            log(f"  ⚠ {category}: {flag}")

    for c in _member_json(z, "suite.json", []):
        if not isinstance(c, dict) or "case" not in c:
            raise BundleError("The bundle's suite list is malformed.")
        case = suite.add_case(c["case"], c.get("type", "functional"), c.get("tags", ""), "bundle")
        if c.get("quarantined"):
            suite.set_quarantine(case.id, True)
    log("Regression suite loaded.")
    for s in _member_json(z, "schedules.json", []):
        if s.get("enabled", True):
            held["schedules_enabled"].append(s.get("name") or s.get("kind") or "")
        try:
            schedules.save({**s, "enabled": False})
        except Exception as exc:
            log(f"schedule '{s.get('name')}' skipped: {exc}")
    held["lessons"] = [x for x in _member_json(z, "lessons.json", []) if isinstance(x, dict)]
    if held["lessons"]:
        log(f"{len(held['lessons'])} lesson(s) held until the knowledge is confirmed.")
    skipped_uploads = 0
    for info in z.infolist():
        if info.filename.startswith("uploads/") and not info.is_dir():
            if info.file_size > MAX_UPLOAD_SIZE:
                skipped_uploads += 1
                continue
            (uploads_dir() / Path(info.filename).name).write_bytes(z.read(info))
    if skipped_uploads:
        log(f"{skipped_uploads} oversized upload(s) skipped.")

    docs, oversized, duplicates = _validate_kb(z)
    store = get_knowledge_store()
    existing = _existing_ids(store, [doc["id"] for doc in docs])
    total = renamed = 0
    batch: list[dict[str, Any]] = []
    for doc in docs:
        meta = {k: v for k, v in (doc.get("metadata") or {}).items() if isinstance(v, str | int | float | bool)}
        meta.update({"provenance": "bundle", "bundle_slug": slug,
                     "bundle_sha256": diff["sha256"][:16], "untrusted": "true"})
        doc_id = doc["id"]
        if doc_id in existing:
            doc_id = f"bundle:{doc_id}"
            renamed += 1
        batch.append({"id": doc_id, "text": doc["text"], "metadata": meta})
        if len(batch) >= 32:
            await store.add_batch(batch)     # redaction choke point: secrets never reach storage/embeddings
            total += len(batch)
            batch = []
    if batch:
        await store.add_batch(batch)
        total += len(batch)
    if renamed:
        log(f"{renamed} document(s) renamed with a 'bundle:' prefix rather than overwriting existing content.")
    if oversized or duplicates:
        log(f"Skipped {oversized} oversized and {duplicates} duplicate document(s).")

    state = {"sha256": diff["sha256"], "imported_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
             "manifest": manifest, "diff": diff, "confirmed": [], "held": held}
    _quarantine_path(slug).write_text(json.dumps(state, indent=1), encoding="utf-8")
    log(f"Done: {total} knowledge document(s) stored as untrusted bundle data. "
        "Confirm the quarantine categories to start using the project; add your own passwords "
        "on Users & roles and tokens on Connections.")
    wanted = {c for c in (confirm or []) if c in CATEGORIES}
    if wanted:
        confirm_quarantine(slug, wanted, log)
    return slug


def _existing_ids(store: Any, ids: list[str]) -> set[str]:
    """Ids already in the target store (best effort), so imports never silently overwrite."""
    try:
        collection = store._get_collection()
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            got = collection.get(ids=ids[i:i + 500], include=[])
            found |= set(got.get("ids") or [])
        return found
    except Exception:
        return set()
