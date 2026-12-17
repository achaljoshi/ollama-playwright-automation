---
description: Exploratory testing session under a charter (QA Agent Team)
argument-hint: <story key> <environment> <charter…>
---

Start a run with `mcp__qa-team__run_start` for the story and environment in $ARGUMENTS, wait for smoke,
then use qa-exploratory-tester with the run id and the charter, then qa-reviewer, and qa-bug-reporter
for any real bugs. Show me the findings and cards.
