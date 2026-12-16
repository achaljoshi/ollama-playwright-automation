# Architecture and data flow

How the QA agent team is built, and what happens to data on the way through. Every box and line in
these diagrams points at the code that makes it (the `*.archgram.yaml` specs under
[`diagrams/`](diagrams/) name the file and line), and `npx archgram check` fails when that code moves.

**The one idea:** the language model only *plans and judges*. Plain code dispatches the work,
enforces the safety rules, checks the evidence and holds every change for your approval.

---

## 1. Runtime: one test run

![You ask for a test from the web page; the server records the task and starts the dispatcher, which claims each work item and runs one QA agent at a time; agents call the local Ollama model only to plan and judge, retrieve from the knowledge base, and reach the application under test only through the policy guard, which refuses production; the evidence gate checks every result, and questions become cards on the board](diagrams/architecture.svg)

| Part | File | What it does |
|---|---|---|
| Web server | [`src/oapw/web/app.py`](../src/oapw/web/app.py), [`extra.py`](../src/oapw/web/extra.py) | The page's API. Listens on 127.0.0.1 only; refuses foreign Host headers; every change needs the page's per-run token |
| Dispatcher | [`src/oapw/team/dispatcher.py`](../src/oapw/team/dispatcher.py) | No model. Claims runnable items, holds dependants of a failed Smoke check, enforces budgets and retries, batches model work, routes results to review |
| Board | [`src/oapw/team/store.py`](../src/oapw/team/store.py), [`board.py`](../src/oapw/team/board.py) | One SQLite file per project: tasks, work items, events, approval cards, regression suite, schedules, baselines |
| QA agents | [`src/oapw/team/agents/`](../src/oapw/team/agents/) | Twenty-nine roles, each a fresh context per work item (table below) |
| Model gate | [`src/oapw/team/llm.py`](../src/oapw/team/llm.py) | The agents' only way to Ollama: one call at a time, page/ticket/KB text marked as *data, never instructions* |
| Knowledge base | [`src/oapw/knowledge/rag.py`](../src/oapw/knowledge/rag.py) | Semantic retrieval; superseded or retired knowledge is never returned |
| Policy guard | [`src/oapw/team/policy.py`](../src/oapw/team/policy.py) | Every browser request and API call: production blocked, writes by environment mode, writes only to the environment's own hosts, STOP switch, ledger |
| Evidence gate | [`src/oapw/team/gates.py`](../src/oapw/team/gates.py) | No evidence, no verdict; secrets left in evidence fail it |

### The agents

| Agent | Model? | Does |
|---|---|---|
| Orchestrator | yes | Definition of Ready; picks the testing types |
| Test Designer | judge | Cases from the story and the KB, one per role where behaviour differs |
| Smoke | no | Every service up, every test user can sign in; gates the rest |
| Functional | yes | Runs a UI case (KB-aware planner, self-healing locators), judges each criterion |
| API | partly | Status, fields, latency, auth; text criteria judged |
| Exploratory | yes | Charter session; server errors, JS errors, broken and slow pages; screen map |
| Accessibility · Performance · Visual · Security | no | axe-core; web vitals vs approved baseline; pixel diff vs approved baseline; headers, cookies, CORS, leakage, anonymous access |
| Cross-browser | yes | UI cases on Firefox and WebKit |
| Access | no | Per role: sign-in, allowed and refused pages and menus; discovers each role's UI |
| Test Data | no | Creates a run's data through the API from recipes, removes it after the tests |
| Cross-user Data | no | Replays each user's API reads as every other user; data across tenants fails |
| API Contract | no | GET operations against the OpenAPI spec: documented status codes, response schemas |
| Phone & Tablet | no | Key pages on emulated iPhone, Pixel and iPad: layout, tap targets, text size |
| Automation Engineer | code model | Playwright TypeScript tests (page objects + specs); proven stable and able to fail; PR/MR on GitHub, GitLab, Bitbucket, Azure DevOps or plain git |
| Story Reviewer | judge | Reviews a story before development; Jira comment draft |
| Bug Re-tester | yes | Re-runs the case that found a bug plus nearby regression cases; Jira comment draft |
| Server Logs | no | App Insights, Seq, Elasticsearch/OpenSearch or Loki errors while a failed test ran |
| Coverage Analyst | no | Endpoints, pages and roles known vs tested; ranked gaps |
| Email Checker | no | Mailpit, MailHog, Mailosaur or IMAP: the expected email arrived, content, link |
| Languages | no | Per locale: untranslated text, raw keys, cut-off labels, `<html lang>` |
| Light Load | no | Opt-in per environment: a few users, error rate and p95 vs budget/baseline |
| Test Management Sync | no | Xray or Zephyr Scale, after approval |
| Reviewer | judge | Fresh re-judgement from raw evidence, with a can-fail question |
| Curator | no | Turns a run into proposal cards |
| Bug Reporter | yes | Drafts the Jira bug; searches open Jira bugs by meaning for duplicates; adds the likely cause and the video |
| Auditor | judge | Weekly look at the team's own metrics |

---

## 2. Knowledge: imported, and learned with approval

![Connectors import your sources into the project's knowledge base, embedded locally; what the agents learn never goes in directly: the Curator turns results into proposal cards, and only your answer runs the appliers that add knowledge, file a Jira bug or save a role's access matrix](diagrams/knowledge-flow.svg)

- **Imported** knowledge (Jira, Confluence, GitHub, GitLab, Bitbucket, SharePoint, uploaded files,
  web pages) is what your organisation already wrote down; syncing it needs no approval. Code syncs
  are incremental. Connectors: [`src/oapw/knowledge/connectors.py`](../src/oapw/knowledge/connectors.py);
  documents are split and embedded by [`documents.py`](../src/oapw/knowledge/documents.py).
- **Learned** knowledge is what the agents observe. It reaches the knowledge base only through a card
  you answer ([`learned.py`](../src/oapw/knowledge/learned.py), [`appliers.py`](../src/oapw/team/appliers.py)):
  stored with who approved it, when, on which environment and with which evidence. What it replaces is
  kept as history and no longer retrieved. When a Jira ticket it relied on changes, a *stale* card asks
  you to re-verify, keep or retire it.

---

## 3. One run, in order

![Part 1: you say test this; the app starts its dispatcher in the background; the planners ask the local model whether the story is ready; Smoke checks services and sign-in against the application; the Test Designer asks the model for cases from the knowledge base](diagrams/test-run-plan.svg)

![Part 2: if Smoke passed, each case runs against the application and returns evidence, otherwise every case is held as an environment issue; each result passes the evidence gate, then the reviewer re-judges it and asks the opposite question; finally the Curator turns the run into cards for you](diagrams/test-run-execute.svg)

---

## Where data lives

| Data | Where | Leaves the machine? |
|---|---|---|
| Project settings | `~/.oapw/projects/<id>/project.toml` | no |
| Passwords, tokens, client secrets | OS keyring | only to the system they belong to |
| Knowledge base | `<data>/chroma/` | no |
| Board, cards, suite, schedules | `<data>/team/team.db` | no |
| Evidence (screenshots, page text, HTTP) | `<data>/team/evidence/` (secrets and PII masked) | no |
| Ledger of writes and blocked requests | `<data>/team/ledger/*.tsv` | no |
| Model prompts and answers | local Ollama | no |
| Approved bug drafts | Jira | yes, on your approval only |

## Trust boundaries

1. **Your browser → the web server:** 127.0.0.1 only, Host check, per-run token on every change.
2. **The model:** sees ticket, page and KB text marked as data; acts only through typed work items.
3. **Agents → the application:** every request through the policy guard; production unreachable.
4. **Anything permanent** (knowledge, Jira, baselines, access matrix): only after your answer.

## Redrawing the diagrams

```bash
npx --yes archgram@0.10.1 check docs/diagrams/architecture.archgram.yaml
npx --yes archgram@0.10.1 build docs/diagrams/architecture.archgram.yaml
```

`check` fails when a file or line a diagram cites is gone; fix the spec, then `build`.
