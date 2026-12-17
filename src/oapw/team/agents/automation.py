"""Automation Engineer — turns an approved test case into a Playwright TypeScript test your team keeps.

Input: a regression-suite case (or a case from a run) and what the team saw when it last ran it: the
steps, the page text and the page's accessibility outline (roles and names, the basis of stable
locators). The code model writes a page object and a spec in the house style (role/label locators,
relative URLs, credentials from environment variables, the production-blocking fixture).

Proof before proposal, all on this machine against the chosen test environment:
  1. code checks: no absolute or foreign URLs, no credentials in code, at least one assertion;
  2. it passes three times in a row (stable);
  3. it fails when one assertion is deliberately broken (it can catch a regression).
One repair round is allowed with the error output. Only a test that passes all three becomes a card:
commit to a branch and open a pull/merge request in the automation repository, keep it local, or
discard it. Nothing is committed or pushed without that answer.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from oapw.project import current
from oapw.team import approvals, automation, board, suite
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.llm import as_data


class GeneratedTest(BaseModel):
    page_object_name: str = ""
    page_object_code: str = ""
    spec_code: str = ""
    notes: str = ""


STYLE = """House style (follow exactly):
- TypeScript, Playwright Test. The spec starts with: import { test, expect } from '../fixtures';
  and imports the page object with: import { <PageObjectName> } from '../pages/<file>.page';
- The page object file starts with: import { type Page, type Locator, expect } from '@playwright/test';
  It is a class taking `page: Page` in the constructor, with readonly Locator fields and async methods
  for the actions. Locators: page.getByRole(role, { name }), getByLabel, getByPlaceholder, getByText,
  getByTestId — in that order of preference. No CSS or XPath unless nothing else identifies the element.
- Navigation uses relative paths only: await page.goto('/path'). Never write a full URL.
- Never write a username, password or token: the session comes from the setup project.
- One test() per case. Every acceptance criterion becomes at least one expect() web-first assertion
  (toBeVisible, toHaveText, toContainText, toHaveURL, toHaveCount, toBeEnabled …). No waitForTimeout.
- API cases use page.request with process.env.E2E_API_URL (or relative paths on the web app) and
  assert status and fields."""


def _latest_evidence(case_id: str, source_item: str) -> tuple[str, str, str]:
    """(page text, accessibility outline, steps log) from the case's most recent passing run."""
    items = [i for i in board.list_items() if (i.spec.get("suite_id") == case_id or i.id == source_item)
             and i.evidence_dir and i.verdict in ("passed", "unverified")]
    items.sort(key=lambda i: i.finished_at, reverse=True)
    for it in items:
        pages = Path(it.evidence_dir) / "pages"
        if not pages.is_dir():
            continue
        found = {"after_steps": "", "aria_after_steps": "", "steps": ""}
        for f in sorted(pages.glob("*.txt")):
            for key in found:
                if f.stem.split("_", 1)[-1] == key:
                    found[key] = f.read_text(encoding="utf-8", errors="replace")
        if any(found.values()):
            return found["after_steps"], found["aria_after_steps"], found["steps"]
    return "", "", ""


@register
class AutomationEngineer(QaAgent):
    name = "automation"
    description = "Writes Playwright TypeScript tests (page objects + specs), proves them stable and able to fail, proposes a PR"
    needs_browser = False
    reviewable = False

    async def _generate(self, ctx: AgentContext, case: dict, page_text: str, aria: str, steps: str,
                        feedback: str = "") -> GeneratedTest:
        prompt = (
            "Write a Playwright TypeScript test for this test case of a web application.\n\n" + STYLE + "\n\n"
            + as_data("test-case", json.dumps(case, indent=1), 3000)
            + (as_data("steps-the-team-performed", steps, 2000) if steps else "")
            + (as_data("accessibility-outline-after-the-steps", aria, 3500) if aria else "")
            + (as_data("page-text-after-the-steps", page_text, 1500) if page_text and not aria else "")
            + (as_data("problems-with-your-previous-attempt", feedback, 3000) if feedback else "")
            + '\nReturn JSON only: {"page_object_name": "JobsPage", "page_object_code": "...", '
              '"spec_code": "...", "notes": "..."}')
        return await ctx.llm.structured(prompt, GeneratedTest, temperature=0.1)

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        sid = ctx.item.spec.get("suite_id", "")
        sc = suite.get(sid) if sid else None
        case = (sc.case if sc else ctx.item.spec.get("case")) or {}
        if not case:
            ctx.evidence.record("test case available", "unverified", method="deterministic", explanation="no case given")
            return AgentResult(verdict="unverified", summary="no case")
        try:                                        # the test gets the values the run used, not {{placeholders}}
            from oapw.team import case_data
            from oapw.team.agents.models import TestCase
            case = case_data.apply(TestCase.model_validate(case)).model_dump()
        except Exception:
            pass
        title = case.get("title", "test")
        page_text, aria, steps = _latest_evidence(sid, sc.source_item if sc else ctx.item.spec.get("source_item", ""))
        if not (aria or page_text):
            ctx.evidence.note("no earlier run of this case was found: locators are based on the steps alone")

        name = automation.slug(title)
        po_class = automation.class_name(title)
        lg = project.login if project else None
        files = automation.scaffold(lg.login_path if lg else "", lg.username_selector if lg else "",
                                    lg.password_selector if lg else "", lg.submit_selector if lg else "")
        project_dir = automation.workspace() / "project"
        automation.prepare(project_dir, files, ctx.evidence.note)
        env_vars = automation.test_env(ctx.env.name, case.get("role", ""))
        spec_rel = f"specs/{name}.spec.ts"

        # Generated code runs only after the owner approves that exact code. When the approval
        # comes back, the approved code (from the card) is run — never a fresh regeneration.
        from oapw.core.sandbox import code_hash
        approved_gen = next((c for c in ctx.answers if c.kind == "code_execution" and c.answer == 1
                             and c.payload.get("case_id", sid) == sid), None)
        declined = next((c for c in ctx.answers if c.kind == "code_execution" and c.answer == 2
                         and c.payload.get("case_id", sid) == sid), None)
        if declined is not None and approved_gen is None:
            ctx.evidence.record("generated code approved to run", "failed", method="deterministic",
                                explanation="the owner declined to run the generated code")
            return AgentResult(verdict="failed", summary=f"{sid or title}: owner declined to run the generated code")

        feedback = ""
        gen = GeneratedTest()
        passed, out = False, ""
        digest = ""
        for attempt in (1, 2):
            if approved_gen is not None and attempt == 1:
                gen = GeneratedTest(page_object_code=approved_gen.payload.get("page_object_code", ""),
                                    spec_code=approved_gen.payload.get("spec_code", ""))
            else:
                gen = await self._generate(ctx, case, page_text, aria, steps, feedback)
            po_name = automation.slug(gen.page_object_name or po_class)
            gen.spec_code = gen.spec_code.replace("'../pages/<file>.page'", f"'../pages/{po_name}.page'")
            problems = automation.check_code(gen.spec_code, gen.page_object_code, ctx.env.hosts)
            if problems:
                feedback = "Fix these: " + "; ".join(problems)
                ctx.evidence.note(f"attempt {attempt}: {feedback}")
                continue
            digest = code_hash(gen.spec_code, gen.page_object_code)
            if not automation.approved_code(digest):
                if automation.code_declined(digest):
                    ctx.evidence.record("generated code approved to run", "failed", method="deterministic",
                                        explanation="the owner declined to run this generated code")
                    return AgentResult(verdict="failed",
                                       summary=f"{sid or title}: owner declined to run the generated code")
                qid = automation.request_code_approval(digest, gen.spec_code, gen.page_object_code,
                                                       agent=self.name, task_id=ctx.task.id, item_id=ctx.item.id,
                                                       title=title, case_id=sid)
                code_ref = ctx.evidence.text("generated_code", f"// awaiting approval (card {qid})\n{gen.spec_code}")
                ctx.evidence.record("generated code approved to run", "unverified", [code_ref], method="deterministic",
                                    explanation=f"waiting for the owner to approve running this code (card {qid})")
                return AgentResult(verdict="unverified", needs_answer=qid,
                                   summary=f"{sid or title}: generated test code awaits owner approval to run ({qid})",
                                   data={"card": qid, "hash": digest})
            (project_dir / "pages").mkdir(exist_ok=True)
            (project_dir / "specs").mkdir(exist_ok=True)
            (project_dir / "pages" / f"{po_name}.page.ts").write_text(gen.page_object_code, encoding="utf-8")
            (project_dir / spec_rel).write_text(gen.spec_code, encoding="utf-8")
            passed, out = await automation.run_spec(project_dir, spec_rel, env_vars, repeat=3, approval_hash=digest)
            ctx.evidence.text(f"run_attempt_{attempt}", out)
            if passed:
                break
            feedback = "The test failed when run. Output:\n" + out[-2500:]
            approved_gen = None       # a repair is new code: it needs its own approval
        code_ref = ctx.evidence.text("generated_code", f"// pages/{automation.slug(gen.page_object_name or po_class)}.page.ts\n"
                                     f"{gen.page_object_code}\n\n// {spec_rel}\n{gen.spec_code}")
        code_ok = passed or not feedback.startswith("Fix these")
        ctx.evidence.record("generated code is acceptable", "passed" if code_ok else "failed", [code_ref],
                            "ok" if code_ok else feedback[:300], method="deterministic")
        ctx.evidence.record("passes three times in a row", "passed" if passed else "failed", [code_ref],
                            "stable" if passed else out[-400:], method="deterministic")
        if not passed:
            (project_dir / spec_rel).unlink(missing_ok=True)
            return AgentResult(verdict="failed", summary=f"could not produce a stable test for {sid or title}")

        mutated = automation.mutate(gen.spec_code)
        can_fail = False
        if mutated:
            mut_rel = f"specs/__mutation__{name}.spec.ts"
            (project_dir / mut_rel).write_text(mutated, encoding="utf-8")
            mut_ok, mut_out = await automation.run_spec(project_dir, mut_rel, env_vars, approval_hash=digest)
            (project_dir / mut_rel).unlink(missing_ok=True)
            can_fail = not mut_ok
            ctx.evidence.text("mutation_run", mut_out)
        ctx.evidence.record("fails when an assertion is broken", "passed" if can_fail else "failed", [code_ref],
                            "the broken copy failed, as it should" if can_fail else
                            "a deliberately broken assertion still passed: the test cannot catch this regression",
                            method="deterministic")
        if not can_fail:
            (project_dir / spec_rel).unlink(missing_ok=True)
            return AgentResult(verdict="failed", summary=f"{sid or title}: the generated test could not fail")

        po_file = f"pages/{automation.slug(gen.page_object_name or po_class)}.page.ts"
        generated = {po_file: gen.page_object_code, spec_rel: gen.spec_code}
        repo = project.automation if project else None
        has_repo = repo is not None and bool(repo.repo_url)
        options = (["Commit and open a pull request", "Keep it in the local folder only", "Discard"] if has_repo
                   else ["Keep it in the local folder only", "Discard"])
        folder = f"{repo.folder}/" if repo is not None and has_repo else ""
        where = (f"{repo.provider} {repo.repo_url} → {repo.folder}/ (base {repo.base_branch})" if repo is not None and has_repo
                 else f"no automation repository set (Integrations page); local folder {project_dir}")
        qid = approvals.ask(
            "automation_pr", self.name, f"Playwright test: {title}"[:200],
            f"Verified on {ctx.env.name}: passed 3 times in a row, and failed when an assertion was broken.\n"
            f"Destination: {where}\n\nFiles:\n" + "\n".join(f"- {folder}{f}" for f in generated)
            + (f"\n\nNotes: {gen.notes[:300]}" if gen.notes else "") + "\n\n" + gen.spec_code[:2500],
            options, rec=1, task_id=ctx.task.id, item_id=ctx.item.id, dedupe_key=f"automate:{sid or name}",
            payload={"case_id": sid, "title": title, "files": generated, "env": ctx.env.name,
                     "project_dir": str(project_dir)})
        automation.record(sid or name, spec_rel, "proposed")
        return AgentResult(verdict="passed", summary=f"{sid or title}: Playwright test ready for review ({qid})",
                           data={"card": qid, "files": list(generated)})
