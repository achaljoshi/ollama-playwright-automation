"""Orchestrator — intake, Definition of Ready, and handing the task out to the right agents.

It never tests anything itself (a coordinator: hands out work, never tests).

  designed cases   functional, api, cross_browser  → Test Designer writes cases from the KB
  charter          exploratory                     → one exploration session on the task's focus
  page-level       accessibility, performance, visual, security → one item each over the key pages
  regression       re-runs regression-suite cases (all, or only those recent code changes affect)

Smoke always runs first and gates everything else on the environment's health.
"""

from __future__ import annotations

import oapw.prompts as prompts
from oapw.team import agents as registry
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent
from oapw.team.agents.models import Readiness
from oapw.team.llm import as_data

DESIGNED = ("functional", "api", "cross_browser")
PAGE_LEVEL = ("accessibility", "performance", "visual", "security")
TESTING_TYPES = (*DESIGNED, "exploratory", *PAGE_LEVEL, "access", "data_access", "contract", "responsive", "regression",
                 "localization", "load", "automation", "coverage")
# Types that are a task of their own: they replace the usual plan.
SOLO_TYPES = ("story_review", "bug_retest")
DEFAULT_TYPES = ("functional", "api")          # what the model may pick when the owner did not say


def kb_ticket(key: str) -> str:
    """The ticket's own document from the KB (exact id lookup, no similarity search)."""
    try:
        from oapw.knowledge.vector_store import get_knowledge_store
        got = get_knowledge_store()._get_collection().get(ids=[f"jira:{key}"], include=["documents"])
        docs = got.get("documents") or []
        return docs[0] if docs else ""
    except Exception:
        return ""


async def fetch_ticket(key: str, refresh: bool = False) -> str:
    """KB first; if missing (or ``refresh``), pull just that ticket from Jira into the KB."""
    text = "" if refresh else kb_ticket(key)
    if text:
        return text
    try:
        from oapw.enterprise.jira_ingest import JiraIngestor
        from oapw.knowledge.connectors import jira_client
        from oapw.project import current
        project = current()
        client = jira_client(project) if project else None
        if await JiraIngestor(client=client).ingest_ticket(key):
            return kb_ticket(key)
    except Exception:
        pass
    return kb_ticket(key)


_AGENT_FOR = {"story_review": "story_reviewer", "bug_retest": "bug_retester"}


def _available(name: str) -> bool:
    return name == "regression" or registry.get(_AGENT_FOR.get(name, name)) is not None


@register
class Orchestrator(QaAgent):
    name = "orchestrator"
    description = "Intake and Definition of Ready; plans which testing agents run"
    reviewable = False

    async def _regression(self, ctx: AgentContext, gate: str = "@0") -> tuple[list[FollowUp], str]:
        from oapw.team import suite
        cases = suite.list_cases(include_quarantined=False)
        since = int(ctx.item.spec.get("since_days") or 0)
        files = suite.changed_files(since) if since else []
        if since and not files:
            note = f"no code changes found in {since} day(s) (or no synced repositories): all {len(cases)} active case(s)"
        elif since:
            hits = await suite.impacted(cases, files)
            ctx.evidence.json("impact", {"since_days": since, "changed_files": files[:300],
                                         "impacted": [{"case": c.id, "why": why} for c, why in hits]})
            note = f"{len(hits)} of {len(cases)} suite case(s) affected by {len(files)} file(s) changed in {since} day(s)"
            cases = [c for c, _ in hits]
        else:
            note = f"all {len(cases)} active suite case(s)"
        follow = [FollowUp(c.type, f"{c.id} {c.title}", {"case": c.case, "suite_id": c.id}, depends_on=[gate])
                  for c in cases if registry.get(c.type)]
        return follow, note

    def _solo(self, ctx: AgentContext, requested: list[str]) -> AgentResult | None:
        """Story reviews and bug re-tests are tasks of their own, with their own small plans."""
        task = ctx.task
        if "story_review" in requested:
            key = ctx.item.spec.get("key") or task.source_ref or task.title
            follow = [FollowUp("story_reviewer", f"Review story {key}", {"key": key})]
            plan = {"focus": f"review {key} before it is built", "types": ["story_review"]}
        elif "bug_retest" in requested:
            bug = ctx.item.spec.get("bug") or task.source_ref
            follow = [FollowUp("smoke", f"Smoke {ctx.env.name}", {"login": True}),
                      FollowUp("bug_retester", f"Re-test {bug}", {"bug": bug}, ["@0"])]
            plan = {"focus": f"re-test {bug}", "types": ["bug_retest"]}
        else:
            return None
        ref = ctx.evidence.json("plan", plan)
        ctx.evidence.record("task planned", "passed", [ref], str(plan["focus"]), method="deterministic")
        return AgentResult(verdict="passed", summary=f"planned {plan['types'][0].replace('_', ' ')}",
                           follow_ups=follow, data={"task_plan": plan})

    async def run(self, ctx: AgentContext) -> AgentResult:
        task = ctx.task
        requested = [t for t in ctx.item.spec.get("types", []) if _available(t)]
        solo = self._solo(ctx, requested)
        if solo is not None:
            return solo
        if requested == ["coverage"]:
            follow_c = [FollowUp("coverage", f"Coverage on {ctx.env.name}", {})]
            return AgentResult(verdict="passed", summary="planned coverage analysis", follow_ups=follow_c,
                               data={"task_plan": {"focus": "coverage", "types": ["coverage"]}})
        automate_existing = requested == ["automation"] and bool(ctx.item.spec.get("suite_ids"))
        needs_design = (not requested or any(t in DESIGNED for t in requested) or requested == ["automation"]) \
            and not automate_existing

        ticket = ""
        readiness = Readiness(focus=task.title, test_types=list(DEFAULT_TYPES))
        if needs_design:
            if task.source == "jira":
                ticket = await fetch_ticket(task.source_ref)
                if not ticket:
                    ref = ctx.evidence.text("intake", f"Ticket {task.source_ref} is not in the KB and could not be fetched.")
                    ctx.evidence.record("ticket available", "failed", [ref], "not in KB; Jira fetch failed",
                                        method="deterministic")
                    if not ctx.answers:
                        qid = ctx.ask(
                            f"{task.source_ref} could not be found",
                            "The ticket is not in the knowledge base and fetching it from Jira failed "
                            "(check Connections → Jira). Test from the task title alone?",
                            ["Test from the title and the KB", "Stop this task"], rec=2,
                            dedupe_key=f"intake:{task.id}")
                        return AgentResult(verdict="unverified", needs_answer=qid, summary="ticket not found")
                    if ctx.answers[0].answer == 2:
                        return AgentResult(verdict="failed", summary="stopped by the owner: ticket not found")

            kb = await ctx.kb(f"{task.title}\n{ticket[:500]}")
            offer = [t for t in DEFAULT_TYPES if _available(t)]
            from oapw.project import current
            project = current()
            if project and len(project.role_names) > 1 and _available("access"):
                offer.append("access")          # role-dependent stories may need the access check
            try:
                readiness = await ctx.llm.structured(prompts.render(
                    "team_ready.j2", title=task.title, ticket=as_data("ticket", ticket, 4000) if ticket else "",
                    kb_context=kb, available_types=offer), Readiness)
            except Exception as exc:
                ctx.evidence.note(f"readiness check fell back to defaults: {exc}")

            if not readiness.ready and readiness.questions and not ctx.answers:
                body = (f"Focus: {readiness.focus or task.title}\nMissing: {'; '.join(readiness.missing) or '—'}\n\n"
                        + "\n".join(f"• {q}" for q in readiness.questions[:3]))
                qid = ctx.ask(f"Not ready to test: {task.title[:80]}", body,
                              ["Test anyway with what the KB says", "Stop: I'll clarify the ticket first"],
                              rec=1, dedupe_key=f"dor:{task.id}")
                return AgentResult(verdict="unverified", needs_answer=qid, summary="waiting on Definition of Ready")
            if ctx.answers and ctx.answers[-1].answer == 2 and ctx.answers[-1].options[1].startswith("Stop"):
                return AgentResult(verdict="failed", summary="stopped by the owner at Definition of Ready")

        types = requested or [t for t in readiness.test_types if t in (*DEFAULT_TYPES, "access") and _available(t)] \
            or [t for t in DEFAULT_TYPES if _available(t)]
        focus = readiness.focus or task.title
        follow = [FollowUp("smoke", f"Smoke {ctx.env.name}", {"login": True})]
        notes: list[str] = []
        gate = "@0"
        from oapw.project import current as _current
        project = _current()
        wanted = ctx.item.spec.get("data")
        recipes = ([n for n in wanted if project.recipe(n)] if wanted is not None else
                   [r.name for r in project.recipes_for(ctx.env.name) if r.auto]) if project else []
        if recipes and registry.get("test_data") is not None:
            follow.append(FollowUp("test_data", f"Create test data: {', '.join(recipes)}"[:200],
                                   {"recipes": recipes, "phase": "setup"}, ["@0"]))
            gate = "@1"
            notes.append(f"test data: {', '.join(recipes)}")

        designed = [t for t in types if t in ("functional", "api")] or (
            ["functional"] if types == ["automation"] and not automate_existing else [])
        if designed or "cross_browser" in types:
            follow.append(FollowUp("test_designer", f"Design tests: {task.title}", {
                "focus": focus, "types": designed or ["functional"], "cross_browser": "cross_browser" in types,
                "ticket": ticket[:6000], "gate": gate}, [gate] if gate != "@0" else []))
        if "exploratory" in types:
            follow.append(FollowUp("exploratory", f"Explore: {focus}"[:200],
                                   {"charter": ctx.item.spec.get("charter") or focus, "login": True}, [gate]))
        if "access" in types:
            follow.append(FollowUp("access", f"Roles & access on {ctx.env.name}",
                                   {"discover": bool(ctx.item.spec.get("discover"))}, [gate]))
        for t in PAGE_LEVEL:
            if t in types:
                follow.append(FollowUp(t, f"{t.capitalize()} check on {ctx.env.name}", {"login": True}, [gate]))
        if "data_access" in types:
            follow.append(FollowUp("data_access", f"Cross-role data access on {ctx.env.name}", {}, [gate]))
        if "contract" in types:
            follow.append(FollowUp("contract", f"API contract (OpenAPI) on {ctx.env.name}", {}, [gate]))
        if "responsive" in types:
            follow.append(FollowUp("responsive", f"Phone and tablet layouts on {ctx.env.name}", {"login": True}, [gate]))
        if "localization" in types:
            follow.append(FollowUp("localization", f"Languages on {ctx.env.name}", {"login": True}, [gate]))
        if "load" in types:
            follow.append(FollowUp("load", f"Light load on {ctx.env.name}",
                                   {k: v for k, v in ctx.item.spec.items() if k in ("users", "seconds")}, [gate]))
        if "coverage" in types:
            follow.append(FollowUp("coverage", f"Coverage on {ctx.env.name}", {}, [gate]))
        if "automation" in types:
            ids = [s for s in ctx.item.spec.get("suite_ids", []) if s]
            for sid in ids:
                follow.append(FollowUp("automation", f"Automate {sid}", {"suite_id": sid}, [gate]))
            if not ids:
                notes.append("passing designed cases will be automated after the run")
        if "regression" in types:
            items, note = await self._regression(ctx, gate)
            follow += items
            notes.append(note)

        plan = {"focus": focus, "types": types, "missing": readiness.missing, "ticket_found": bool(ticket),
                "kb_sources": ctx.kb_used[:10], "notes": notes,
                "automate_after": "automation" in types and not ctx.item.spec.get("suite_ids")}
        ref = ctx.evidence.json("plan", plan)
        ctx.evidence.record("task planned", "passed", [ref], f"types: {', '.join(types)}" +
                            (f"; {'; '.join(notes)}" if notes else ""), method="deterministic")
        return AgentResult(verdict="passed", summary=f"planned {', '.join(types)}" + (f" — {notes[0]}" if notes else ""),
                           follow_ups=follow, data={"task_plan": plan})
