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
"""

from __future__ import annotations

import io
import json
import re
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import tomli_w

FORMAT = "qa-agent-team-bundle"
VERSION = 1
MAX_MEMBER = 200 * 1024 * 1024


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
    for info in z.infolist():
        name = info.filename
        if name.startswith(("/", "\\")) or ".." in Path(name).parts or info.file_size > MAX_MEMBER:
            raise BundleError(f"Refusing an unsafe file in the bundle: {name}")
    try:
        manifest = json.loads(z.read("manifest.json"))
    except (KeyError, ValueError) as exc:
        raise BundleError("The bundle has no manifest.") from exc
    if manifest.get("format") != FORMAT:
        raise BundleError("This is not a QA Agent Team bundle.")
    return manifest


async def import_bundle(data: bytes, slug: str, log=print) -> str:
    """Create a new project from a bundle, make it active, and load its suite, schedules and knowledge."""
    from oapw import project as projects
    from oapw.knowledge.connectors import uploads_dir
    from oapw.knowledge.vector_store import get_knowledge_store
    from oapw.team import lessons, schedules, suite
    manifest = read_manifest(data)
    slug = (slug or manifest.get("slug") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", slug):
        raise BundleError("Project id: lower-case letters, digits and dashes only.")
    if any(p.slug == slug for p in projects.list_projects()):
        raise BundleError(f"A project '{slug}' already exists here: choose another id.")
    z = zipfile.ZipFile(io.BytesIO(data))
    d = tomllib.loads(z.read("project.toml").decode("utf-8"))
    d.pop("data_dir", None)
    p = projects.Project.from_dict(slug, d)
    projects.save(p)
    projects.activate(slug)
    log(f"Project '{p.name}' created as {slug} and made active.")

    for c in json.loads(z.read("suite.json")):
        case = suite.add_case(c["case"], c.get("type", "functional"), c.get("tags", ""), "bundle")
        if c.get("quarantined"):
            suite.set_quarantine(case.id, True)
    log("Regression suite loaded.")
    for s in json.loads(z.read("schedules.json")) if "schedules.json" in z.namelist() else []:
        try:
            schedules.save(s)
        except Exception as exc:
            log(f"schedule '{s.get('name')}' skipped: {exc}")
    for x in json.loads(z.read("lessons.json")) if "lessons.json" in z.namelist() else []:
        lessons.add(x["kind"], x["criterion"], x["verdict"], x.get("observed", ""), x.get("note", ""), x.get("source", ""))
    for info in z.infolist():
        if info.filename.startswith("uploads/") and not info.is_dir():
            (uploads_dir() / Path(info.filename).name).write_bytes(z.read(info))

    store = get_knowledge_store()
    names = [n for n in ("knowledge/learned.jsonl", "knowledge/all.jsonl") if n in z.namelist()]
    total = 0
    for name in names:
        lines = [x for x in z.read(name).decode("utf-8").splitlines() if x.strip()]
        log(f"Adding {len(lines)} knowledge document(s) from {name} (embedding them on this machine) …")
        batch: list[dict[str, Any]] = []
        for line in lines:
            doc = json.loads(line)
            meta = {k: v for k, v in (doc.get("metadata") or {}).items() if isinstance(v, str | int | float | bool)}
            batch.append({"id": doc["id"], "text": doc["text"], "metadata": meta})
            if len(batch) >= 32:
                await store.add_batch(batch)
                total += len(batch)
                batch = []
                if total % 640 == 0:
                    log(f"  {total} documents …")
        if batch:
            await store.add_batch(batch)
            total += len(batch)
    log(f"Done: {total} knowledge document(s). Add your own passwords on Users & roles and tokens on Connections.")
    return slug
