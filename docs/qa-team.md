# QA Agent Team

A team of QA agents that tests **any** web application on your own machine: connect your knowledge
sources, build a knowledge base, start the app, and tell it what to test ("test ABC-1234", "test this"
on a story, a nightly regression). Planning, test design and judging run on the model provider you
choose (Claude through the Anthropic API, AWS Bedrock or Microsoft Foundry; Azure OpenAI; GitHub Models;
or Ollama on your machine); dispatching, safety and approvals are plain code. How it is built: [architecture-overview.md](architecture-overview.md).

## Start

Open **QA Agent Team** from Spotlight, Launchpad or the Dock (created once from **System → Add QA
Agent Team to Applications**; first-time install: [getting-started.md](getting-started.md)). It
starts the web app if needed (and Ollama, only when Ollama is used) and the scheduler, and opens
`http://127.0.0.1:7130`. Nothing is run from a terminal:

| On the **System** page | |
|---|---|
| Model provider | the one provider every agent uses, its settings, its key or token (saved in the OS keyring), its three models, **Test connection** |
| Knowledge base search | the Voyage AI key, **Rebuild the knowledge base with Voyage AI**, deleting the old one |
| Cost and limits | this month's model cost and tokens, the budget per run and per month, test cases per story |
| Ollama, Models, Which model does what | only when Ollama is used: status, downloads, the model for each tier, the memory saver |
| Browsers | install Firefox and WebKit for cross-browser runs |
| App icon | add QA Agent Team to Applications |
| Start at login | keep it running so schedules and the story watcher always fire |

The web app listens on 127.0.0.1 only, refuses other Host headers, and every change needs a per-run
token embedded in the page, so other sites open in your browser cannot drive it.

## A new project in five steps

1. **Projects → New project** (or *Import from an existing .env* for an application already set up with `OAPW_URL_*` variables).
   Each project has its own folder, `~/.oapw/projects/<id>/`, with its own knowledge base, runs and
   approvals.
2. **Setup** — each environment and its application URLs (main web app, API, any other app), its
   sign-in page, which environment is production (never tested), how to sign in when the form is
   unusual, key pages, and where approved bugs are filed. Change a URL here and every agent uses the
   new one on its next run.
   **Users & roles** — the roles of your application (what each is for, what it can and cannot
   reach, where it lands) and one test user per role per environment (passwords go to the OS
   keyring). *Verify sign-in* signs in with the agents' own code and shows a screenshot.
3. **Connections** — add your sources, *Test connection*, then *Sync*:

   | Source | What it brings | Needs |
   |---|---|---|
   | Jira | tickets, stories, acceptance criteria, bugs (JQL) | site URL, email, API token |
   | Confluence | specs and how-tos (CQL) | site URL, email, API token |
   | GitHub / GitLab / Bitbucket | source code: routes, validation, messages, components | repos, a read token (or SSH) |
   | SharePoint | documents in a site folder (Microsoft Graph) | tenant, app id, client secret (Sites.Read.All) |
   | Uploaded documents | PDF, Word, PowerPoint, Excel, Markdown, HTML, CSV, JSON, .feature | drop the files on the page |
   | Web pages | a help centre or public docs | page URLs |

4. **Knowledge base** — browse, filter and search everything, open any document, delete one.
   **Ask the KB** answers questions from it with numbered sources.
5. **Stories** — your Jira work (any JQL). Tick stories and *Test this*, or turn on the **story
   watcher** to test a story automatically when it reaches e.g. "Ready for QA".

## Roles: when the UI changes by user

Many applications show different menus and allow different pages per role (for example
administrators, managers, contractors and field staff). The team handles this in four places:

- **Users & roles page** — declare the roles and, per environment, which test user plays each role.
  Access lists take paths (`/admin/users`) or menu labels (`Reports`).
- **Discover roles** — signs in as every role, records each role's menu and the pages it can open,
  then tries the pages only *other* roles were shown. A page hidden from a role's menu but still
  reachable fails (a classic access-control gap). The learned lists come to you as an *access
  matrix* card; approving writes them into the project, editable afterwards.
- **Access agent** (`Roles & access` type) — on every run, each role signs in in a clean session,
  must reach its "can access" entries and be refused its "cannot access" ones (redirect,
  401/403/404, back to sign-in, or an "access denied" message from Setup → How to sign in).
- **Test Designer and Functional** — the designer knows every role, what it may reach and whether it
  has a test user here, and writes one case per role where behaviour differs (plus a negative case).
  Each case signs in as its own role; a case for a role with no test user is *unverified*, never
  run as somebody else. Smoke checks that every test user can still sign in.

## Model providers

The whole team uses **one** provider, chosen on **System → Model provider**:

| Provider | Models | Credentials |
|---|---|---|
| Claude (Anthropic API) | `claude-opus-5-5` strong and code, `claude-haiku-5-5` fast (any Claude model id) | API key in the keyring, or `ANTHROPIC_API_KEY`, or a Claude Console sign-in (`ant auth login`) |
| Claude on AWS Bedrock | `anthropic.claude-opus-5-5` … | your AWS credentials (a profile or the default chain); region on the page |
| Claude on Microsoft Foundry | your deployment names | API key in the keyring; the resource name on the page |
| Azure OpenAI | your deployment names | API key in the keyring; the endpoint (and an API version, or the v1 API) |
| GitHub Models | catalog ids such as `publisher/model` | a GitHub token in the keyring |
| Ollama | models on this machine | none |

Each provider fills the three tiers (strong, fast, code); the model router still decides which tier
each call uses. Cloud calls:

- **Structured answers.** They are enforced by the provider while the model writes (Claude: `output_format`; OpenAI-style: strict JSON schema, or JSON mode when a model does not take one), so a design or a verdict always fits its shape.
- **Effort.** It is set per intent: high for designing and reviewing, medium for judging and planning, low for browser steps and drafts.
- **Refusals.** If the model declines, the item is marked *unverified* with the reason. On the Anthropic API the server first retries on another model by itself; on Bedrock and Foundry you can name a fallback model.
- **Parallel.** Calls run a few at a time, with no local lock, and more than one work item runs at once.
- **Cost.** Each call's tokens and dollars are recorded (`.oapw/team/usage/`); the run page shows what the run cost.
- **Budgets.** When the run's or the month's budget is reached, no more calls are made and the waiting work is *blocked* with the reason until you raise it. Defaults: $5 per run, $100 per month.

Prices are the providers' list prices for Claude models; set your own for other models (`settings.json`
`"prices": {"<model>": [input, output]}` in $ per million tokens). With a cloud provider and Voyage
embeddings, Ollama is not started, checked or called at all.

## Knowledge base search (Voyage AI)

The knowledge base is searched by meaning, through embeddings:

- **Voyage AI.** Code is embedded with `voyage-code-4`. Jira, Confluence, documents and lessons are embedded with `voyage-4-large`. The two are kept in separate collections, because vectors from different models must not be compared. A search limited to code asks one collection; an open search asks both and merges the rankings.
- **Ollama `nomic-embed-text`.** The local option, and what every knowledge base uses until it is rebuilt.

**Rebuild the knowledge base with Voyage AI** (System page) works in three steps:

1. It re-embeds the Jira, Confluence, document and lesson text already stored; nothing is fetched again. If it stops part-way, running it again continues where it stopped.
2. It switches searches to Voyage.
3. It syncs every code repository again in full.

The old collection stays until you delete it. A rebuild of a large knowledge base is about 10 million tokens, inside Voyage's free allowance for these models.

### How a search finds its sources

1. **Tickets and wiki pages are split by section.** Each ticket and page is kept whole as Markdown in a
   local copy (`kb_raw.sqlite3` in the data folder, secrets removed) and indexed as chunks of about 300
   tokens that never cross a section, each starting with the ticket's or page's header and its
   `Section: A > B` path. Empty folder pages are skipped.
2. **Similarity and keywords.** Each search asks Voyage for the closest entries and also runs a local
   keyword (BM25) search, which finds exact terms such as field names, labels and error codes.
3. **Reranking.** Voyage's reranker reads the question with about 30 candidates and orders them; its score
   decides what is kept (agents: 0.3; Ask the KB: 0.5, below which it answers "I don't know based on the available documents.").
4. **One chunk per ticket or page**, its neighbouring chunks added so the model reads the context.

Every step can be switched off. The settings, their defaults and what each does are in
`src/oapw/knowledge/rag_config.py`; change them in the `"rag"` section of `~/.oapw/settings.json`, for
example `"rag": {"rerank": false}`.

### Measuring retrieval

Keep an evaluation set in the project folder (`~/.oapw/projects/<slug>/eval/questions.jsonl`; the format is
described in `src/oapw/knowledge/evaluate.py`), then:

```bash
qa-team kb eval --label baseline
qa-team kb eval --label no-rerank --set rerank=false
qa-team kb eval-compare ~/.oapw/projects/<slug>/eval/results/<baseline>.json ~/.oapw/projects/<slug>/eval/results/<no-rerank>.json
qa-team kb eval --mode ask --min recall=0.8 --min refusal=0.8
```

`qa-team kb refresh-index` rebuilds the search and keyword indexes from what is stored (no tokens), for
example after a large clean-up. Ask the KB logs each question, the sources found and the answer to
`<data folder>/logs/ask_kb.jsonl`. The evaluation behind the defaults is in `docs/rag-audit.md`.

## The QA team in Claude Code (a Claude plan, no API key)

With a Claude plan (Pro, Max, Team) and no API key, Claude Code does the team's thinking while this app
keeps what makes a run trustworthy: the knowledge base (Voyage search, keyword search, reranking), the
browser with its safety policy (test environments only, writes only where allowed, sign-in from the
keyring), the evidence of every step, the checks that need no model, and the owner's approvals.
`.mcp.json` starts `qa-team mcp` (an MCP server over stdio) when Claude Code opens this repository;
`.claude/agents` holds the subagents and `.claude/commands` the commands.

| Subagent | Model | Does, through the app |
|---|---|---|
| `qa-story-reviewer` | Sonnet | Gaps, ambiguities and conflicts with the code and other tickets; a readiness verdict |
| `qa-test-designer` | Opus | Story → conditions → searches → cited test cases with test data → saved for approval |
| `qa-functional-tester` | Sonnet | Runs each case step by step in the app's browser; a verdict and screenshots per criterion |
| `qa-exploratory-tester` | Sonnet | Charter-driven exploration in the app's browser; findings with screenshots |
| `qa-reviewer` | Opus | Judges every criterion from the raw evidence, with a can-fail check and a classification |
| `qa-bug-reporter` | Sonnet | Bug drafts with steps, expected and actual, evidence and a duplicate check |
| `qa-bug-retester` | Sonnet | Re-tests a fixed bug and nearby suite cases; drafts the Jira comment |
| `qa-automation-engineer` | Sonnet | Playwright TypeScript from a passing case, proven stable and able to fail |
| `qa-auditor` | Haiku | The team's metrics and readiness, with suggestions |
| `qa-kb-researcher` | Haiku | Answers questions from the knowledge base with numbered citations |

The checks that need no model run in the app as before: smoke, accessibility, security, performance,
visual, access, data access, contract, load, responsive, localization and coverage, plus test data,
email and server logs, the Curator and test-management sync.

Commands, in Claude Code opened in this repository (approve the `qa-team` server the first time):

```text
/test-story ABC-123 qa accessibility security    # review → design → run → test → review → bugs
/design-tests ABC-123 qa
/review-story ABC-123
/explore ABC-123 qa the worker list filters
/retest-bug ABC-456 qa
/automate T12
/audit-team
```

Claude Code's tests are work items of the app's run: their steps, screenshots, console errors, blocked
requests, trace and video are the item's evidence, the reviewer's verdict shows over the tester's on the
run page, and the Curator turns the finished run into knowledge, bug and suite proposals. Items driven
from Claude Code are never picked up by the app's own agents. Designs are saved in the project folder
(`~/.oapw/projects/<slug>/designs/`). Bugs, knowledge updates, Jira comments and automation are cards
the owner answers.

Runs count against the Claude plan's usage limit (`/usage` in Claude Code); the app's run and monthly
budgets apply only to API keys. On a Pro plan, test one story at a time.

## How test cases are designed

1. **Sources.** The designer gathers and tags what it will design from:
   - `STORY`: the ticket itself;
   - `JIRA-n`: tickets the story names, related stories, and earlier bugs in the same area;
   - `CODE-n`: the files the story names (at the cited lines), plus code found by searching for rules, errors, permissions and endpoints;
   - `CONF-n`: wiki pages;
   - `LEARNED-n`: lessons you approved.
   A cloud model gets about 150,000 characters of these: up to 15 tickets, 30 code pieces and 8 wiki pages, and whole files
   the story names. A local model gets the best 10,000 characters.
2. **Conditions.** The model lists every testable condition: each acceptance criterion, validation, boundary, error, permission
   check, state change, security point and regression. A cloud model first **searches the knowledge base itself**
   (`kb_search`, `kb_fetch`) for what the gathered sources miss: field rules, error messages, roles, states, earlier bugs,
   files and tickets it has not seen. What it finds is tagged like the rest, and the run page lists its searches. Each
   condition carries the tags that state it; a tag that does not exist is dropped, never invented.
3. **Cases.** The model writes cases covering the conditions, most important first. *Test cases per story* on the System page
   sets how many (default 30 with a cloud model, 10 with Ollama, at most 50). Conditions no case covers are listed on the run page.
4. **Where each case came from.** Shown as chips (Story, Jira, Code, Confluence, Learned) that link to the source, worked out
   from the tags rather than the model's own titles. *Knowledge used* lists every source with its reason.
5. **Test data.** Every case lists what it needs and uses each value as `{{name}}` in its steps, path and body. Inputs
   (`length:51`, `invalid_email`, `xss`, `number:1..10` …) are generated, because a small model cannot count characters
   and should not write script payloads. An `xss` payload only sets a flag: the Functional agent then checks, without the
   model, that the script never ran. Records that must already exist come from the run's recipes or from *Known test data*.
   A case missing one is reported as *needs test data* instead of being run blind. Typing the value on the run page saves
   it for that environment and runs the waiting cases again.

**Code index.** C#, TypeScript/TSX, JavaScript, Python, Java and Go are parsed into real syntax trees (tree-sitter), so
every class, interface, type, method, function, React component and hook is found with its exact extent and its doc
comment. Overloads keep their own entries, and each class lists its members. Other files are read in overlapping windows.
Long functions are stored as consecutive parts, so nothing past the first 1,500 characters is lost. Each source file also
gets a *rules* entry listing, with line numbers, its validation attributes and calls, thrown and returned errors, role
checks, routes, and HTML rendering or sanitising. A repository indexed by an older version of the parser is re-indexed
in full on its next Knowledge sync.

**Documents.** PDF, Word, PowerPoint, Excel and HTML are converted to Markdown by Docling, which keeps headings, lists and
tables. Chunks never cross a section and start with their section path. OCR is off: a scanned PDF without a text layer
gives no text.

## The agents

| Agent | Does | Model |
|---|---|---|
| Orchestrator | Definition of Ready, picks the testing types, hands out work | 3b |
| Test Designer | lists the story's test conditions from the story, related tickets and bugs, code rules, wiki pages and lessons, then writes cases covering them; each case shows its sources and its test data | judge |
| Smoke | every service up, main app + API + login → gates the rest (a down env is not "bugs") | none |
| Functional | runs a UI case (KB-aware planner, self-healing locators), judges each criterion | 3b |
| API | status, required fields, latency; reuses the app's own login session | none + 3b for text criteria |
| Exploratory | charter session; finds 5xx, JS errors, broken and slow pages; builds a screen map | 3b |
| Accessibility | axe-core on the key pages | none |
| Performance | web vitals vs budgets and the **approved** baseline | none |
| Visual | pixel diff vs the **approved** baseline screenshot | none |
| Security (passive) | headers, cookie flags, mixed content, error leakage, CORS, anonymous API access | none |
| Cross-browser | re-runs UI cases on Firefox and WebKit | 3b |
| Access | per role: sign-in, landing page, allowed and refused pages/menus; discovers each role's UI | none |
| Test Data | creates a run's data through the API from your recipes (Test data page), removes it after the tests | none |
| Cross-user Data | replays each test user's API reads (record IDs) as every other user; data across tenants fails | none |
| API Contract | GET operations vs the environment's OpenAPI spec: documented status, response schema; endpoint changes → KB proposal | none |
| Phone & Tablet | key pages on iPhone 13, Pixel 7, iPad Mini: no sideways scrolling, 24 px tap targets, text ≥ 12 px, viewport, script errors | none |
| Automation Engineer | Playwright **TypeScript** tests (page objects + specs, role/label locators, credentials from env vars); passes 3× and must fail when an assertion is broken; then a PR/MR card | code model (`qwen2.5-coder:7b`, falls back to the judge, then 3b) |
| Story Reviewer | before development: missing/vague/untestable criteria, conflicts with tickets, code or docs, forgotten roles; Jira comment draft | judge |
| Bug Re-tester | re-runs the case that found the bug (or one written from the report) plus up to 3 nearby regression cases; "Fixed / Still failing" comment draft | 3b only for bugs it did not file |
| Server Logs | for every failed test: errors and exceptions from App Insights, Seq, Elasticsearch/OpenSearch or Loki in that time window; added to the bug draft | none |
| Coverage Analyst | endpoints (OpenAPI + code routes), pages and roles vs what runs exercised in 30 days; gaps ranked by recent code changes and bugs | none |
| Email Checker | the email a case expects (Mailpit, MailHog, Mailosaur, IMAP): arrived, subject, phrases, link opens inside the environment | none |
| Languages | per locale (Integrations → Languages): untranslated share, raw keys/placeholders, cut-off text, `<html lang>` | none |
| Light Load | opt-in per environment: 5 users × 30 s by default (max 20 × 120 s), GET only; < 1 % errors and p95 under 2 s or 1.5 × baseline | none |
| Test Management Sync | after a run with designed cases: publish to Xray (Test issues + execution) or Zephyr Scale (cases + cycle) | none |
| Evidence Reviewer | re-judges every result from raw evidence only, with a can-fail check | judge |
| Curator | after a run: drift decisions, knowledge proposals, bug drafts, suite proposals, stale knowledge | none |
| Bug Reporter | drafts the Jira bug with steps, expected (KB-cited), actual, screenshots, duplicate check | 3b |
| Auditor | weekly look at the team's own metrics; suggestions as a card | judge |

## Which model does what (model router)

Every model call says what it is for, and the router (`core/model_router.py`) picks the model, so
quality goes where it decides the result and the machine stays usable:

| Intent | Tier | Used for |
|---|---|---|
| plan | strong | planning a run, checking a story is ready |
| design | strong | designing test cases, turning a bug into a test case |
| review | strong | reviewing a story before it is built |
| evaluate | strong | judging each check against its evidence, the Evidence Reviewer, the auditor |
| answer | strong | Ask the KB |
| code | code | Playwright TypeScript (falls back to strong) |
| act | fast | stepping through pages, finding elements, fixing a failed step |
| draft | fast | bug drafts, short summaries |

With a cloud provider the tiers are that provider's models (for Claude: Opus 5.5 strong and code,
Haiku 5.5 fast). With Ollama they default to `qwen2.5:7b` (strong), `qwen2.5:3b` (fast) and
`qwen2.5-coder:7b` (code); the System page recommends bigger models on machines with more memory
(16 GB: 14b strong). Change a
tier's model or move an intent to another tier on **System → Which model does what**. A model that is
not downloaded falls back along its tier chain (noted once in the activity log).

**Memory saver** (Ollama only, on by default): only one chat model is in memory at a time (switching unloads the
other first), models unload after 2–3 idle minutes and as soon as the queue is empty, act/draft calls
use a smaller context, and the dispatcher runs work that starts on the model already loaded first.

## What needs you (Approvals)

Nothing waits silently: every decision is a card, answered on the **Approvals** page (or
`qa-team team answer`). You can edit a proposal's text or a bug's description before approving.

| Card | When | Your options |
|---|---|---|
| Knowledge update | an agent learned something (screen map, verified behaviour) | add / reject (remembered) |
| Drift | the KB expects X, the app does Y | app right → update KB · app wrong → bug draft · business decision |
| Stale | a ticket that approved knowledge relied on has changed | re-verify · keep · retire |
| Bug draft | a confirmed real bug; similar open Jira bugs are listed with a similarity score | file in Jira · add to the existing bug as a comment · discard |
| Self-healing | a regression case struggled because the screen changed | save the proposed steps · keep as is |
| Recorded flow | you recorded a flow (Record a flow) | add to the suite · suite + knowledge base · discard |
| Daily digest | the daily summary is ready (unless you allowed sending without asking) | send · don't send |
| Automated test | the Automation Engineer proved a Playwright test | commit + pull/merge request · keep locally · discard |
| Jira comment | a story review or a bug re-test result | post the comment · don't post |
| Test management | a run's cases and results are ready | publish · don't publish |
| Coverage gaps | untested areas, most important first | start a run that designs tests for them · not now |
| Regression suite | passing cases from a run | add them · skip |
| Baseline | first performance numbers / screenshot of a page | adopt · reject |
| Access matrix | what each role was found to reach (Discover roles) | save to Users & roles · reject |
| Question | unclear requirement, missing ticket | as offered |

Approved knowledge is stored with provenance (who, when, evidence, environment). Knowledge it
replaces is kept as history (superseded) and is no longer retrieved by the agents.

## Rules the code enforces

| Rule | Where |
|---|---|
| Production is never a target: refused by name (prod/production/live), by `mode = denied`, and every request to a production host is blocked — reads included | `team/envs.py`, `team/policy.py` |
| Writes depend on the environment: **full** (dev/qa) for agents allowed to write; **allowlist** (rc); **read_mostly** (stg, login only) | `team/policy.py` |
| Writes never leave the environment's own hosts | `team/policy.py` |
| Sign-in through a hosted identity provider (AWS Cognito, Auth0, Microsoft Entra/B2C, Okta, or a host listed under *Sign-in hosts*) is allowed, but only its sign-in calls: sign-up, password and profile changes there stay blocked | `team/policy.py` |
| STOP (dashboard or `qa-team team stop`) halts everything and refuses every write | `team/dispatcher.py` |
| Every write and every blocked request is in the ledger, secrets masked | `team/ledger.py` |
| A verdict counts only with evidence; secrets left in evidence fail the gate | `team/gates.py` |
| A fresh reviewer re-judges from raw evidence; a pass that "also passes" the opposite claim is unverified | `team/agents/reviewer.py` |
| Nothing enters the KB, Jira or a baseline without your approval | `knowledge/learned.py`, `team/appliers.py` |
| Page, ticket and KB text is given to the model as data, never as instructions | `team/llm.py` |
| One model loaded at a time; judge-model work is batched after the rest | `team/llm.py`, `team/dispatcher.py` |

## Pages

Dashboard (checklist, new run, release readiness) · Stories · Test runs (live pipeline, evidence,
screenshots, video and step-by-step trace of failures, likely cause, correct a verdict, report/JUnit
download, add to suite, run again) · Approvals · Regression suite (impact mode: only cases affected by
code changed in the last N days; flaky detection and quarantine; self-healing proposals) · Insights
(readiness per environment, results per day, reviewer overturn rate, agent metrics, story
traceability, what the team learned from you) · **Release go/no-go** (per Jira fix version and
environment, PDF) · **Compare environments** · **Record a flow** · Ask the KB · Knowledge base ·
Connections · Setup (environments, URLs, OpenAPI spec, deploy watcher) · Users & roles (tenant per
test user) · **Test data** (recipes) · Schedules (recurring runs, deploy watcher, daily digest) ·
System · Activity · Projects (share a project as a bundle, import one).

## How the orchestrator uses the new agents

| You ask for… | It plans |
|---|---|
| a story review (Stories → Review, or the review watcher) | only the Story Reviewer — no environment is touched |
| a bug re-test (Stories → Re-test, or the re-test watcher for bugs the team filed) | health check → Bug Re-tester → re-run + nearby cases → report (runs even if the re-run fails) |
| "Automate" on regression cases | the Automation Engineer per case, after the health check |
| "Automate (TypeScript)" on a run | the usual run; after the Curator, the passing designed cases are automated |
| Languages / Light load / Coverage on a run | one item each, after the health check (and test data) |
| any run | Server Logs for each failed test; Email Checker after each case that expects an email; Test Management Sync after the Curator |

Integrations page: automation repository (provider, https URL, base branch, folder, branch prefix,
token), test mailbox, test management, story-review and re-test watchers, languages, and per
environment the server-log source and whether light load checks are allowed.

## More than running tests

| Feature | How it works |
|---|---|
| Duplicate check | before a bug draft reaches you, open Jira bugs are searched live and in the KB, ranked by meaning; ≥ 85 % similar → "add as a comment" is recommended |
| Deploy watcher | per environment: a version URL (regex or JSON key path) or the web app's bundle names; a change creates a run (default: health check + impacted regression) |
| Trace and video | every browser item records both; kept only when the item does not pass (System page: always / off); traces open in Playwright's viewer served by this app |
| Likely cause | ranks commits of the last 7 days in the synced repositories by code similarity and by names from the failing pages, errors and criteria; added to bug drafts |
| Learns from you | "Correct this verdict" and your bug decisions are stored as lessons; the 3 most similar go into the judge and reviewer prompts as examples (Insights lists and deletes them) |
| Self-healing | a regression case with failed or retried steps gets proposed new steps (same intent, same checks) as a card |
| Teach by showing | Playwright's recorder opens signed in as a role; the recording becomes plain steps and checks; typed passwords become `<password>`; the session file is deleted afterwards |
| Test data | each case lists its data: inputs are generated from a rule (exact lengths, invalid formats, harmless script markers), existing records come from the run's recipes or *Known test data* per environment, never from the model; a case missing one is not run and the run page asks for the value, then runs it again. Recipes: API calls with `{{run}}` and saved values; setup after Smoke, teardown after the tests (even failed ones); writes follow the environment's mode |
| Compare environments | same pages and role in two environments: status, final URL, title, headings, menu, script errors, load time, build; plus regression results side by side |
| Release go/no-go | coverage 30 + quality 40 + bugs 20 + regression 10; GO ≥ 85 with no open blocker or failed run, CONDITIONAL ≥ 65 |
| Daily digest | Teams / Slack webhook or SMTP email; secrets in the keyring; each digest is a card unless you allow sending without asking |
| Share a project | a .zip of set-up, suite, schedules, lessons, learned knowledge and uploads (optionally the whole KB); no passwords, tokens or personal sign-in names |

## Commands (optional)

Everything above is in the web page. The same actions exist as commands, for CI or scripting:

```bash
qa-team serve                                   # the web app
qa-team project list | create | use | import-env
qa-team -p my-app kb stats                        # any command, for a given project
qa-team team task ABC-1234 --env qa              # the orchestrator plans it
qa-team team task "checkout" --env qa --types functional,api,accessibility
qa-team team dispatch [--loop]                  # run queued work
qa-team team board | show T3 | cards | answer Q4 1 --note "…"
qa-team tick                               # due schedules + story watcher (cron/launchd)
qa-team team stop "reason" | resume
qa-team team agents | ledger
```

Schedules and the story watcher run inside the web app; with *Start at login* on, they always fire.

## Where things live

```
~/.oapw/projects/<id>/project.toml     the project (no secrets)
~/.oapw/projects/<id>/data/            its KB (chroma), cache, repos, uploads, team/
  team/team.db                          tasks, items, events, cards, suite, schedules, baselines
  team/evidence/W7/a1/                  evidence.json, shots/, pages/, http/, data/, console.txt
  team/ledger/YYYY-MM-DD.tsv            every outward or blocked action
  team/baselines/<env>/                 approved visual baselines
  team/agents.toml                      optional overrides (models, budgets, max_parallel)
```
