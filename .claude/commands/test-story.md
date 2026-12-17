---
description: Test a Jira story end to end with the QA Agent Team (design, run, review, bugs, knowledge)
argument-hint: <story key> [environment] [app checks, e.g. accessibility security]
---

Act as the QA team's orchestrator for $ARGUMENTS (story key first, then an optional test environment,
then optional app checks). Production is never tested. Run the steps in order, one subagent at a time:

1. **Ready?** Use qa-story-reviewer on the story. If its verdict is "not ready", stop and show me its
   questions.
2. **Design.** Use qa-test-designer for the story and environment.
3. **Run.** Call `mcp__qa-team__run_start` with the story, the environment and any app checks I named
   (accessibility, security, performance, visual, access, data_access, contract, load, responsive,
   localization, coverage). Check `run_status` until smoke is done; if smoke failed, stop and tell me why.
4. **Test.** Use qa-functional-tester on the run with the high-priority cases first, then the rest, in
   groups of about five cases per subagent call.
5. **Review.** Use qa-reviewer on the run.
6. **Bugs.** If the reviewer found real bugs, use qa-bug-reporter for them.
7. **Wrap up.** Check `run_status` until the app's checks and its Curator have finished. Then show me:
   cases by final verdict, app check results, bug draft cards, knowledge proposals and other open cards,
   and anything that could not be tested (with the reason).
