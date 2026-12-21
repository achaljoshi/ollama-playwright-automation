"""Filing an approved bug draft in Jira (create the issue, attach the screenshots)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

from oapw.project import Project, connector_secret


class FilingError(RuntimeError):
    pass


def _adf(text: str) -> dict[str, Any]:
    content = []
    for block in text.split("\n\n"):
        lines = block.split("\n")
        para: list[dict[str, Any]] = []
        for i, line in enumerate(lines):
            if i:
                para.append({"type": "hardBreak"})
            if line:
                para.append({"type": "text", "text": line})
        content.append({"type": "paragraph", "content": para or [{"type": "text", "text": " "}]})
    return {"type": "doc", "version": 1, "content": content}


def _connect(project: Project) -> tuple[str, str]:
    """(site URL, Authorization header) of the first Jira connector."""
    conns = project.connectors_of("jira", enabled_only=True)
    if not conns:
        raise FilingError("no Jira connector configured (Connections page)")
    conn = conns[0]
    site = (conn.settings.get("site_url") or "").rstrip("/")
    email = conn.settings.get("email", "")
    token = connector_secret(project.slug, conn, "token")
    if not (site and email and token):
        raise FilingError("the Jira connector is missing its site, email or token")
    return site, "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()


def _attach(c: httpx.Client, key: str, files: list[str]) -> None:
    # Issue #25: attachment failures are surfaced, never silent — a bug
    # filed "with evidence" that has none is worse than a loud failure.
    for path in [Path(p) for p in files][:6]:
        if path.is_file() and path.stat().st_size < 10_000_000:
            r = c.post(f"/rest/api/3/issue/{key}/attachments", headers={"X-Atlassian-Token": "no-check"},
                       files={"file": (path.name, path.read_bytes())})
            if r.status_code not in (200, 201):
                raise FilingError(
                    f"Jira refused the attachment {path.name} for {key} "
                    f"({r.status_code}): {r.text[:200]}")


def add_comment(project: Project, key: str, text: str) -> str:
    """Post a plain comment on an issue (story reviews, re-test results)."""
    site, auth = _connect(project)
    with httpx.Client(base_url=site, timeout=30, headers={"Authorization": auth, "Accept": "application/json"}) as c:
        r = c.post(f"/rest/api/3/issue/{key}/comment", json={"body": _adf(text)})
        if r.status_code not in (200, 201):
            raise FilingError(f"Jira refused the comment ({r.status_code}): {r.text[:300]}")
    return key


def comment_bug(project: Project, key: str, payload: dict[str, Any]) -> str:
    """Add an approved draft to an existing issue as a comment (the same problem seen again)."""
    site, auth = _connect(project)
    text = f"Seen again by the QA Agent Team ({payload.get('env', '')}): {payload['summary']}\n\n{payload['description']}"
    with httpx.Client(base_url=site, timeout=30, headers={"Authorization": auth, "Accept": "application/json"}) as c:
        r = c.post(f"/rest/api/3/issue/{key}/comment", json={"body": _adf(text)})
        if r.status_code not in (200, 201):
            raise FilingError(f"Jira refused the comment ({r.status_code}): {r.text[:300]}")
        if project.bugs.attach_screenshots:
            _attach(c, key, payload.get("files", []))
    return key


def file_bug(project: Project, payload: dict[str, Any]) -> str:
    """Create the issue; returns its key. Raises FilingError with a reason the owner can act on."""
    conns = project.connectors_of("jira", enabled_only=True)
    if not conns:
        raise FilingError("no Jira connector configured (Connections page)")
    if not project.bugs.project_key:
        raise FilingError("no Jira project key for bugs (Setup → Bug filing)")
    conn = conns[0]
    site = (conn.settings.get("site_url") or "").rstrip("/")
    email = conn.settings.get("email", "")
    token = connector_secret(project.slug, conn, "token")
    if not (site and email and token):
        raise FilingError("the Jira connector is missing its site, email or token")
    auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()

    # Issue #25: idempotent filing. The applier retries answered cards, so
    # a timeout-after-create would file the same bug twice. A stable
    # idempotency label is written at creation and searched first.
    import hashlib as _hashlib
    idem = "oapw-" + _hashlib.sha256(
        f"{project.bugs.project_key}|{payload['summary']}|{payload['description']}".encode()
    ).hexdigest()[:16]
    fields = {
        "project": {"key": project.bugs.project_key},
        "issuetype": {"name": project.bugs.issue_type or "Bug"},
        "summary": payload["summary"][:250],
        "description": _adf(payload["description"]),
        "labels": [lbl.replace(" ", "-") for lbl in project.bugs.labels] + [idem],
    }
    with httpx.Client(base_url=site, timeout=30, headers={"Authorization": auth, "Accept": "application/json"}) as c:
        # Best-effort pre-check: if the search itself fails, fall through
        # and file — a broken dedupe check must not block filing entirely.
        try:
            found = c.get("/rest/api/3/search", params={
                "jql": f'project = {project.bugs.project_key} AND labels = "{idem}"',
                "fields": "key", "maxResults": 1})
            if found.status_code in (200, 201):
                issues = (found.json() or {}).get("issues") or []
                if issues:
                    key = issues[0]["key"]
                    if project.bugs.attach_screenshots:
                        _attach(c, key, payload.get("files", []))
                    return key
        except Exception:
            pass
        r = c.post("/rest/api/3/issue", json={"fields": fields})
        if r.status_code not in (200, 201):
            raise FilingError(f"Jira refused the issue ({r.status_code}): {r.text[:300]}")
        key = r.json()["key"]
        if project.bugs.attach_screenshots:
            _attach(c, key, payload.get("files", []))
    return key
