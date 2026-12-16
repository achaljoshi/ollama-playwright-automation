# QA Agent Team

A team of QA agents that tests **any** web application on your own machine: connect your knowledge
sources, build a knowledge base, start the app, and tell it what to test ("test ABC-1234", "test this"
on a story, a nightly regression). Planning and judging run on a local Ollama model; dispatching,
safety and approvals are plain code. How it is built: [architecture-overview.md](architecture-overview.md).

## Start

Open **QA Agent Team** from Spotlight, Launchpad or the Dock (created once from **System → Add QA
Agent Team to Applications**; first-time install: [getting-started.md](getting-started.md)). It
starts the web app if needed, which starts Ollama (one model in memory at a time) and the scheduler,
and opens `http://127.0.0.1:7130`. Nothing is run from a terminal:

| On the **System** page | |
|---|---|
| Ollama | status, Start / Stop, start automatically with QA Agent Team |
| Models | what is installed; **Download** with progress (`qwen2.5:3b`, `nomic-embed-text`, optional `qwen2.5:7b`) |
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

## The agents

| Agent | Does | Model |
|---|---|---|
| Orchestrator | Definition of Ready, picks the testing types, hands out work | 3b |
| Test Designer | positive / negative / boundary cases from the story + KB (no invented requirements) | judge |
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
| Test data | recipes of API calls with `{{run}}` and saved values; setup after Smoke, teardown after the tests (even failed ones); writes follow the environment's mode |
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
