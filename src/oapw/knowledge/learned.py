"""Learned knowledge — what the agents find out while testing, added to the KB only with approval.

Requirements keep changing, so the app and the KB disagree all the time, and only the owner can say
which one is right. Every change is a ``kb_proposal`` card:

  new     an observation (screen map, verified behaviour, endpoint, baseline)  → add / reject
  drift   the KB expects X, the app does Y                                       → app right: update KB
                                                                                   app wrong: draft a bug
                                                                                   business decision
  stale   a ticket this knowledge relied on changed since it was approved       → re-verify / keep / retire

Approved knowledge is stored with provenance (approved_by, approved_at, evidence, env, task) and the
document it replaces is kept with ``superseded_by`` — history is never deleted, just no longer
retrieved. A rejected proposal is remembered and not raised again.
"""

from __future__ import annotations

import getpass
import hashlib
import json
from typing import Any

from oapw.team import approvals, ledger
from oapw.team.store import now

OPTIONS = {
    "new": ["Add to the knowledge base", "Reject"],
    "drift": ["App is right: update the knowledge base", "App is wrong: draft a bug", "Needs a business decision"],
    "stale": ["Re-verify: queue a test run", "Still correct: keep it", "Retire it from the knowledge base"],
}
REJECT_OPTION = {"new": 2, "drift": 0, "stale": 0}   # 0 = no option means "never raise again"


def _store():
    from oapw.knowledge.vector_store import get_knowledge_store
    return get_knowledge_store()


def _hash(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def jira_fingerprints(keys: list[str]) -> dict[str, str]:
    """Hash of each ticket's current KB text, to notice later edits."""
    if not keys:
        return {}
    try:
        got = _store()._get_collection().get(ids=[f"jira:{k}" for k in keys], include=["documents"])
        return {i.removeprefix("jira:"): _hash(d or "") for i, d in zip(got["ids"], got["documents"], strict=False)}
    except Exception:
        return {}


def propose(
    kind: str,
    title: str,
    text: str,
    agent: str = "curator",
    task_id: str = "",
    item_id: str = "",
    env: str = "",
    evidence: list[str] | None = None,
    affects_doc_id: str = "",
    affects_text: str = "",
    jira_keys: list[str] | None = None,
    dedupe_key: str = "",
    body_extra: str = "",
    extra: dict[str, Any] | None = None,
) -> str | None:
    """Raise a kb_proposal card. Returns its id, or None if the owner already rejected this proposal."""
    if kind not in OPTIONS:
        raise ValueError(kind)
    key = dedupe_key or f"kb:{kind}:{_hash(title + text)}"
    reject = REJECT_OPTION[kind]
    if reject and approvals.was_rejected(key, reject):
        return None
    body = []
    if affects_text:
        body.append(f"Knowledge base currently says:\n{affects_text[:800]}")
    body.append(("Proposed:\n" if kind != "stale" else "Knowledge:\n") + text[:1500])
    if body_extra:
        body.append(body_extra)
    if evidence:
        body.append("Evidence: " + ", ".join(evidence[:6]))
    payload = {"proposal": kind, "title": title, "text": text, "env": env, "evidence": evidence or [],
               "affects_doc_id": affects_doc_id, "jira_keys": jira_keys or [], **(extra or {})}
    return approvals.ask("kb_proposal", agent, title, "\n\n".join(body), OPTIONS[kind],
                         rec=1, task_id=task_id, item_id=item_id, payload=payload, dedupe_key=key)


async def _upsert(doc_id: str, text: str, meta: dict[str, Any]) -> None:
    await _store().add(doc_id, text, meta)


def _sync(coro) -> Any:
    """Appliers are synchronous; run the async store call in a private loop."""
    import asyncio
    import threading
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["v"] = asyncio.run(coro)
        except Exception as exc:  # pragma: no cover - surfaced below
            result["e"] = exc

    t = threading.Thread(target=run)
    t.start()
    t.join()
    if "e" in result:
        raise result["e"]
    return result.get("v")


def _mark(doc_id: str, **fields: Any) -> bool:
    col = _store()._get_collection()
    got = col.get(ids=[doc_id], include=["metadatas"])
    if not got.get("ids"):
        return False
    meta = dict(got["metadatas"][0] or {})
    meta.update({k: v for k, v in fields.items() if v is not None})
    col.update(ids=[doc_id], metadatas=[meta])
    return True


def add_learned(card: approvals.Card) -> str:
    """Store approved knowledge with provenance; supersede the document it replaces."""
    p = card.payload
    doc_id = f"learned:{_hash(p['title'] + p['text'])}"
    meta = {
        "source": "learned", "title": p["title"], "env": p.get("env", ""),
        "approved_by": card.approver or getpass.getuser(), "approved_at": card.answered_at or now(),
        "card": card.id, "task": card.task_id, "evidence": ", ".join(p.get("evidence", []))[:1000],
        "supersedes": p.get("affects_doc_id", ""), "jira_keys": ",".join(p.get("jira_keys", [])),
        "jira_fingerprints": json.dumps(jira_fingerprints(p.get("jira_keys", []))),
    }
    _sync(_upsert(doc_id, f"# {p['title']}\n\n{p['text']}", meta))
    if p.get("affects_doc_id"):
        _mark(p["affects_doc_id"], superseded_by=doc_id, superseded_at=now())
    ledger.log("curator", "kb-learned", f"{doc_id} ← {card.id} ({p['title']})", card.task_id)
    return f"added {doc_id}"


def apply(card: approvals.Card) -> str:
    """Applier for kb_proposal cards."""
    p = card.payload
    kind = p.get("proposal", "new")
    if kind == "new":
        return add_learned(card) if card.answer == 1 else "rejected"
    if kind == "drift":
        if card.answer == 1:
            return add_learned(card)
        if card.answer == 2:
            from oapw.team import board
            if card.task_id and p.get("bug_spec"):
                item = board.add_item(card.task_id, "bug_reporter", f"Bug draft: {p['title'][:80]}", p["bug_spec"])
                return f"bug draft queued as {item.id}"
            return "noted as a bug (no failing evidence to draft from)"
        return "recorded: needs a business decision"
    if kind == "stale":
        doc_id = p.get("affects_doc_id", "")
        if card.answer == 1:
            from oapw.team.service import create_task
            env = p.get("env") or ""
            try:
                task = create_task(f"Re-verify: {p['title']}", env)
                return f"re-verification queued as {task.id}"
            except Exception as exc:
                return f"could not queue a re-verification: {exc}"
        if card.answer == 2 and doc_id:
            _mark(doc_id, verified_at=now(),
                  jira_fingerprints=json.dumps(jira_fingerprints(p.get("jira_keys", []))))
            return "kept and re-stamped"
        if card.answer == 3 and doc_id:
            _mark(doc_id, retired=True, retired_at=now())
            return "retired"
    return "no action"


def check_stale(log=None) -> list[str]:
    """Raise a 'stale' card for learned knowledge whose source tickets changed since approval."""
    from oapw.knowledge.vector_store import KnowledgeStoreUnavailable
    try:
        col = _store()._get_collection()
    except KnowledgeStoreUnavailable:     # no knowledge base installed: nothing learned can be stale
        return []
    got = col.get(where={"source": "learned"}, include=["metadatas", "documents"])
    raised: list[str] = []
    for doc_id, meta, text in zip(got.get("ids", []), got.get("metadatas", []), got.get("documents", []), strict=False):
        meta = meta or {}
        if meta.get("retired") or meta.get("superseded_by") or not meta.get("jira_keys"):
            continue
        keys = [k for k in meta["jira_keys"].split(",") if k]
        then = json.loads(meta.get("jira_fingerprints") or "{}")
        current = jira_fingerprints(keys)
        changed = [k for k in keys if k in then and k in current and then[k] != current[k]]
        if not changed:
            continue
        qid = propose("stale", f"Changed tickets: {meta.get('title', doc_id)}", text or "",
                      env=meta.get("env", ""), affects_doc_id=doc_id, jira_keys=keys,
                      dedupe_key=f"kb:stale:{doc_id}:{'-'.join(current[k] for k in changed)}",
                      body_extra="Changed since approval: " + ", ".join(changed))
        if qid:
            raised.append(qid)
            if log:
                log(f"  stale: {meta.get('title', doc_id)} ({', '.join(changed)} changed) → {qid}")
    return raised
