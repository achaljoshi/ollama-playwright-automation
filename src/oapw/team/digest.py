"""Daily digest — the last day of testing in a few lines, to Teams, Slack or email.

Sending a message leaves this machine, so by default every digest is an approval card ("Send" /
"Don't send") showing exactly what will be sent. Only if the owner turns on *Send without asking*
(Schedules → Daily digest) does it go out directly. Webhook URLs and the SMTP password live in the OS
keyring, never in project files.
"""

from __future__ import annotations

import datetime as dt
import json
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import httpx

from oapw.team import approvals, board, insights, ledger
from oapw.team.store import team_dir

TESTS = insights.TESTS


def _state_path():
    return team_dir() / "digest.json"


def _last_sent() -> str:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8")).get("last", "")
    except (OSError, ValueError):
        return ""


def _mark(at: dt.datetime) -> None:
    _state_path().write_text(json.dumps({"last": at.isoformat(timespec="seconds")}), encoding="utf-8")


def compose(hours: int = 24) -> dict[str, Any]:
    from oapw.project import current
    from oapw.team import deploys
    project = current()
    since = (dt.datetime.now() - dt.timedelta(hours=hours)).isoformat()
    tasks = [t for t in board.list_tasks() if t.created_at >= since]
    lines = [f"**QA Agent Team: {project.name if project else ''} — last {hours} hours**", ""]
    total = {"passed": 0, "failed": 0, "unverified": 0}
    for t in tasks:
        tests = [i for i in board.list_items(t.id) if i.agent_type in TESTS]
        c = {v: sum(i.verdict == v for i in tests) for v in total}
        for v in total:
            total[v] += c[v]
        lines.append(f"- {t.id} {t.title[:80]} ({t.env}): {t.status} — {c['passed']} passed, {c['failed']} failed, "
                     f"{c['unverified']} unverified")
    if not tasks:
        lines.append("- No test runs.")
    lines.insert(2, f"Runs: {len(tasks)} · tests passed {total['passed']}, failed {total['failed']}, "
                    f"unverified {total['unverified']}")
    lines.insert(3, "")
    filed = [c for c in approvals.list_cards(kind="bug_draft") if c.status == "applied" and c.answered_at >= since
             and (c.answer == 1 or c.answer_label.startswith("Add to "))]
    if filed:
        lines += ["", f"Bugs filed or updated: {len(filed)}"] + [f"- {c.title[:100]}" for c in filed[:8]]
    builds = [d for d in deploys.history(50) if d["seen_at"] >= since and d["task_id"]]
    if builds:
        lines += ["", "New builds tested:"] + [f"- {d['env']}: {d['version']} → {d['task_id']}" for d in builds[:6]]
    ready = insights.readiness(days=7)
    if ready:
        lines += ["", "Readiness (last 7 days):"] + [
            f"- {r['env']}: {r['call']} ({round(r['pass_rate'] * 100)}% of {r['cases']} cases passing)" for r in ready]
    waiting = len(approvals.list_cards(status="open"))
    if waiting:
        lines += ["", f"Waiting for the owner: {waiting} card(s)."]
    title = f"QA digest {dt.date.today().isoformat()}" + (f" · {project.name}" if project else "")
    return {"title": title, "text": "\n".join(lines), "runs": len(tasks), **total}


def channels() -> list[str]:
    from oapw.project import current, notify_secret
    p = current()
    if p is None:
        return []
    n = p.notify
    out = []
    if n.teams and notify_secret(p.slug, "teams_webhook"):
        out.append("teams")
    if n.slack and notify_secret(p.slug, "slack_webhook"):
        out.append("slack")
    if n.email_to and n.smtp_host:
        out.append("email")
    return out


def propose(hours: int = 24) -> str:
    """A digest card showing exactly what will be sent and where."""
    d = compose(hours)
    where = channels()
    if not where:
        raise RuntimeError("No channel is set up: add a Teams or Slack webhook, or email settings (Schedules page).")
    body = f"Will be sent to: {', '.join(where)}\n\n{d['text']}"
    return approvals.ask("digest", "digest", d["title"], body, ["Send", "Don't send"], rec=1,
                         payload={"title": d["title"], "text": d["text"], "channels": where},
                         dedupe_key=f"digest:{dt.date.today().isoformat()}")


def send(title: str, text: str, where: list[str]) -> str:
    from oapw.project import current, notify_secret
    p = current()
    if p is None:
        raise RuntimeError("no active project")
    done = []
    if "teams" in where:
        url = notify_secret(p.slug, "teams_webhook")
        card = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                        "version": "1.4", "body": [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium"},
                                                   {"type": "TextBlock", "text": text, "wrap": True}]}}]}
        r = httpx.post(url, json=card, timeout=20)
        if r.status_code >= 300:
            raise RuntimeError(f"Teams refused the digest ({r.status_code}): {r.text[:200]}")
        done.append("Teams")
    if "slack" in where:
        r = httpx.post(notify_secret(p.slug, "slack_webhook"), json={"text": f"*{title}*\n{text}"}, timeout=20)
        if r.status_code >= 300:
            raise RuntimeError(f"Slack refused the digest ({r.status_code}): {r.text[:200]}")
        done.append("Slack")
    if "email" in where:
        n = p.notify
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, n.smtp_from or n.smtp_user, ", ".join(n.email_to)
        msg.set_content(text.replace("**", ""))
        with smtplib.SMTP(n.smtp_host, n.smtp_port, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            if n.smtp_user:
                s.login(n.smtp_user, notify_secret(p.slug, "smtp_password"))
            s.send_message(msg)
        done.append(f"email ({len(n.email_to)})")
    ledger.log("digest", "sent", f"{title} → {', '.join(done)}")
    return "sent to " + ", ".join(done)


def apply(card: approvals.Card) -> str:
    if card.answer != 1:
        return "not sent"
    p = card.payload
    return send(p["title"], p["text"], p.get("channels", []))


def tick(log=None, at: dt.datetime | None = None) -> str:
    """Once a day at the set time: a digest card (or a direct send, if the owner chose that)."""
    from oapw.project import current
    p = current()
    if p is None or not p.notify.daily_at:
        return ""
    at = at or dt.datetime.now()
    if p.notify.weekdays_only and at.weekday() >= 5:
        return ""
    hh, mm = (int(x) for x in p.notify.daily_at.split(":"))
    slot = at.replace(hour=hh, minute=mm, second=0, microsecond=0)
    last = _last_sent()
    if at < slot or (last and last >= slot.isoformat()):
        return ""
    _mark(at)
    try:
        if p.notify.auto_send:
            d = compose()
            out = send(d["title"], d["text"], channels())
        else:
            out = f"digest card {propose()}"
    except Exception as exc:
        out = f"digest: {exc}"
    if log:
        log(out)
    return out
