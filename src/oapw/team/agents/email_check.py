"""Email checker — did the application send the email a test expected, and does its link work?

Queued by the Functional agent right after a case that expects an email (the Test Designer adds the
expectation when a story mentions invitations, resets, notifications …). It waits up to 90 seconds for
the message in the project's test mailbox (Integrations page), then checks: it arrived, the subject,
the expected phrases in the body, and that the expected link opens without an error — inside the
environment only, under the same policy as every other request.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from urllib.parse import urlparse

from oapw.project import current, scoped_secret
from oapw.team import mailbox
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import pick_persona
from oapw.team.agents.models import TestCase

WAIT_S = 90
POLL_S = 5


@register
class EmailCheck(QaAgent):
    name = "email_check"
    description = "Checks the email a test expected: arrived, subject, content, and that its link works"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        from oapw.team import case_data
        case, _ = case_data.prepare(ctx, TestCase.model_validate(ctx.item.spec["case"]))
        want = case.email
        if want is not None:
            want = want.model_copy(update={"subject_contains": case_data.fill(want.subject_contains, case_data.values(case)),
                                           "body_contains": [case_data.fill(b, case_data.values(case))
                                                             for b in want.body_contains]})
        if project is None or want is None or not project.mailbox.type:
            ctx.evidence.record("email received", "unverified", method="deterministic",
                                explanation="no test mailbox configured (Integrations page)")
            return AgentResult(verdict="unverified", summary="no mailbox")
        to = want.to
        if not to or "{user}" in to:
            persona = pick_persona(project, ctx.env.name, case.role) or pick_persona(project, ctx.env.name)
            to = (to or "{user}").replace("{user}", persona.username if persona else "")
        if "@" not in to:
            ctx.evidence.record("email received", "unverified", method="deterministic",
                                explanation=f"no email address to look for ('{want.to}')")
            return AgentResult(verdict="unverified", summary="no address")
        since = dt.datetime.fromisoformat(ctx.item.spec.get("since") or dt.datetime.now().isoformat()).astimezone()
        secret = scoped_secret(project.slug, "mailbox")
        found: list[dict] = []
        deadline = asyncio.get_running_loop().time() + WAIT_S
        while True:
            try:
                found = [m for m in await mailbox.messages(project.mailbox, secret, to, since)
                         if not want.subject_contains or want.subject_contains.lower() in m["subject"].lower()]
            except Exception as exc:
                ctx.evidence.record("email received", "unverified", method="deterministic",
                                    explanation=f"mailbox: {type(exc).__name__}: {str(exc)[:200]}")
                return AgentResult(verdict="unverified", summary="mailbox unreachable")
            if found or asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(POLL_S)
        if not found:
            ref = ctx.evidence.text("mailbox", f"Looked for: to {to}, subject containing '{want.subject_contains}', "
                                    f"received after {since.isoformat()}, for {WAIT_S}s in the {project.mailbox.type} mailbox.\n"
                                    "Nothing matched.")
            ctx.evidence.record(f"an email reaches {to}" + (f" with '{want.subject_contains}'" if want.subject_contains else ""),
                                "failed", [ref], f"nothing arrived within {WAIT_S}s", method="deterministic")
            return AgentResult(verdict="failed", summary=f"no email to {to}")
        msg = found[0]
        ref = ctx.evidence.text("email", f"To: {to}\nSubject: {msg['subject']}\nReceived: {msg['received']}\n\n{msg['body']}"
                                + "\n\nLinks:\n" + "\n".join(msg["links"]))
        ctx.evidence.record(f"an email reaches {to}", "passed", [ref], f"'{msg['subject']}' at {msg['received']}",
                            method="deterministic")
        if want.subject_contains:
            ctx.evidence.record(f"subject contains '{want.subject_contains}'", "passed", [ref], msg["subject"], method="deterministic")
        for phrase in want.body_contains:
            ok = phrase.lower() in msg["body"].lower()
            ctx.evidence.record(f"email says '{phrase}'", "passed" if ok else "failed", [ref],
                                "found" if ok else "not in the email body", method="deterministic")
        if want.link_contains:
            link = next((u for u in msg["links"] if want.link_contains in u), "")
            if not link:
                ctx.evidence.record(f"email has a link with '{want.link_contains}'", "failed", [ref],
                                    "no such link", method="deterministic")
            elif urlparse(link).hostname not in ctx.env.hosts:
                ctx.evidence.record(f"the '{want.link_contains}' link opens", "unverified", [ref],
                                    f"the link goes to {urlparse(link).hostname}, outside {ctx.env.name}: not opened",
                                    method="deterministic")
            else:
                try:
                    resp = await ctx.page.goto(link, wait_until="domcontentloaded", timeout=30000)  # type: ignore[union-attr]
                    status = resp.status if resp else 0
                    shot = await ctx.evidence.screenshot(ctx.page, "email_link")  # type: ignore[arg-type]
                    ctx.evidence.record(f"the '{want.link_contains}' link opens", "passed" if status < 400 else "failed",
                                        [ref, shot], f"HTTP {status} at {ctx.page.url}", method="deterministic")  # type: ignore[union-attr]
                except Exception as exc:
                    ctx.evidence.record(f"the '{want.link_contains}' link opens", "failed", [ref],
                                        f"{type(exc).__name__}: {str(exc)[:150]}", method="deterministic")
        return AgentResult(verdict=ctx.evidence.overall, summary=f"email to {to}: {ctx.evidence.overall}")
