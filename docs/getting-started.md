# Getting started: test any web application from scratch

This guide takes you from an empty machine to a QA agent team testing **your** application. It
takes about an hour, most of it waiting for downloads and the first knowledge-base sync. Nothing
here is specific to one product: every application is a *project* you set up in the web page.

> **What you end with:** a local web app at `http://127.0.0.1:7130` where you pick a story and click
> **Test this**. A team of agents plans the test, checks the environment, designs cases from your
> own tickets, docs and code, runs them for every user role, has each result re-judged, and brings
> back only the decisions that need you.

| | |
|---|---|
| **Runs on** | macOS, Linux or Windows (WSL2). 8 GB RAM works; 16 GB is comfortable |
| **Leaves your machine** | Only the requests to *your* test environments and *your* sources (Jira, Git …) |
| **Never touched** | Production — refused by name and blocked at the network layer |

---

## 1. Install the tools (once per machine)

| Tool | Why | Install |
|---|---|---|
| Python 3.11 or 3.12 | the app | [python.org](https://www.python.org/downloads/) or `pyenv install 3.12` |
| Poetry | dependencies | `pipx install poetry` |
| Git | code connectors | usually present; `git --version` |
| A model provider | the thinking | a Claude (Anthropic) API key, Claude on AWS Bedrock or Microsoft Foundry, Azure OpenAI, GitHub Models, or [Ollama](https://ollama.com/download) on this machine |
| Voyage AI key (recommended) | knowledge base search | [voyageai.com](https://www.voyageai.com); without it, Ollama's `nomic-embed-text` is used |

Then, **once**, in a terminal (this is the only time you need one):

```bash
git clone <this repository> qa-agent-team && cd qa-agent-team
poetry install -E knowledge -E cloud && poetry run playwright install chromium && poetry run qa-team serve
```

`-E knowledge` adds Docling for reading PDF, Word, PowerPoint and Excel documents (it brings PyTorch, about
1 GB); `-E cloud` adds the Claude and OpenAI SDKs for the cloud providers. Voyage AI and the tree-sitter
code parsers are always installed.

The page opens at `http://127.0.0.1:7130`. From now on everything happens there:

1. **System → Add QA Agent Team to Applications.** An app icon appears in `~/Applications`: open it
   from Spotlight, Launchpad or the Dock. It starts QA Agent Team if it is not running and opens the
   page. You can close the terminal.
2. **System → Start QA Agent Team when I log in** (optional, recommended): it is then always running,
   so schedules and the story watcher fire even when no page is open.
3. **System → Model provider.** Pick the provider every agent uses, fill in its settings, paste its key
   (it goes to the OS keyring) and press **Test connection**. Then set **Knowledge base search**: paste
   the Voyage AI key. If a knowledge base already exists, press **Rebuild the knowledge base with
   Voyage AI**. **Cost and limits** sets the budget per run and per month.
   *With Ollama instead:* **System → Models → Download** a fast model (`qwen2.5:3b`), a strong one
   (`qwen2.5:7b`, about 5 GB) and `nomic-embed-text`. Ollama is started and stopped with QA Agent Team,
   one model in memory at a time.
4. **System → Install Firefox and WebKit** only if you want cross-browser runs.

The dashboard's **Getting started** checklist follows the steps below.

---

## 2. Create the project

**Projects → New project.** Give it an id (`acme-portal`) and a name. Each project has its own
folder, `~/.oapw/projects/<id>/`, holding its settings, knowledge base, runs and approvals, so
several applications never mix.

> Already using an oapw `.env` with `OAPW_URL_{ENV}_{SERVICE}` variables? Use **Import from an existing
> .env** instead: environments, Atlassian settings and repositories come across, and *Reuse data
> folder* keeps an existing knowledge base.

---

## 3. Setup: where the application runs and how to sign in

**Setup → Environments and URLs.** Add one entry per environment.

| Field | Example | Notes |
|---|---|---|
| Environment | `qa` | `dev`, `qa`, `rc`, `stg` … any names |
| Mode | `full` | what agents may change, below |
| Application URLs | `web` → `https://app.qa.acme.com`, `api` → `https://api.qa.acme.com` | add any other app of that environment (`reports`, `admin` …) |
| Sign-in page | `https://login.qa.acme.com` | optional; only when sign-in lives elsewhere |

| Mode | Agents that may write | Use for |
|---|---|---|
| `full` | create and change test data | dev, qa |
| `allowlist` | only on the paths you list | rc |
| `read_mostly` | sign-in only | staging |
| `denied` | nothing — the environment is production | prod |

An environment named `prod`, `production`, `prd` or `live` is production whatever its mode. Also
fill **Production host suffixes** (`acme.com`): any request to those hosts is blocked, reads
included. Change a URL here later and every agent uses the new one on its next run.

**Setup → How to sign in.** Leave it empty first. Common forms (including email-then-password)
work on their own. Fill it only if *Verify sign-in* (next step) fails: the sign-in path, a text that
is visible once signed in (`Sign out`), or CSS selectors for an unusual form. *Texts that mean
"access denied"* help the role checks recognise a refusal.
If your app signs in through its own identity server on another host (Keycloak, IdentityServer),
add that host to *Sign-in hosts*; AWS Cognito, Auth0, Microsoft and Okta are recognised already.

**Setup → Key pages.** Paths the accessibility, performance, visual and security agents visit:
`/dashboard`, `/workers`, `/reports`.

**Setup → Bug filing.** The Jira project key and issue type for approved bug drafts.

---

## 4. Users & roles: who the agents sign in as

Most business applications change by role: a manager sees menus a field worker does not. Tell
the team about it once, and every run tests each role on its own.

1. **Roles.** Add each role (`gc-admin`, `subcontractor`, `worker` …) with a one-line description.
   You can leave *Can access* / *Cannot access* empty for now.
2. **Test users.** The grid has one row per role and one column per test environment. Enter a test
   account's username and password in each cell you need. Passwords go to the operating system's
   keyring (macOS Keychain, Windows Credential Manager, Secret Service), never into a file.
3. **Save**, then **Verify sign-in** in each cell. It signs in with the agents' own code and shows a
   screenshot of where it landed. Fix anything that fails now; use accounts **without MFA**.
4. **Discover roles** on one environment. The team signs in as every role, records each role's menu
   and the pages it can open, then tries the pages only *other* roles were shown. A page hidden from
   a role but still reachable is reported as a failure. The learned lists arrive as an
   **access matrix** card in Approvals; approve it and they are saved to the roles, editable later.

---

## 5. Connections: build the knowledge base

The agents design and judge tests from what your organisation already wrote down. **Connections →
Add a source**, fill the form, **Test connection**, then **Sync now**.

| Source | What it brings | What you need |
|---|---|---|
| **Jira** | stories, acceptance criteria, bugs | site URL, account email, an [API token](https://id.atlassian.com/manage-profile/security/api-tokens); one JQL per line, e.g. `project = ACME AND created >= -365d` |
| **Confluence** | specs, how-tos, decisions | same Atlassian token; CQL such as `space = ACME AND type = page` |
| **GitHub** | routes, validation rules, messages, components | a fine-grained token with *Contents: read*; repos as `owner/repo branch` |
| **GitLab** | the same, cloud or self-hosted | a token with `read_repository`; your GitLab URL if self-hosted |
| **Bitbucket** | the same | an API token with *Repositories: read* (or SSH URLs and your SSH key) |
| **SharePoint** | documents in a site folder | an Entra app registration with the *Sites.Read.All* application permission (admin consent), its tenant id, client id and a client secret |
| **Uploaded documents** | PDFs, Word, PowerPoint, Excel, Markdown, HTML, CSV, JSON, Gherkin `.feature` | drag and drop on the page |
| **Web pages** | a public help centre or product docs | the page URLs |

Tokens and secrets are kept in the OS keyring and are scrubbed from every log and error. Code
syncs are incremental after the first one. **Knowledge base** lets you browse, filter and search
everything; **Ask the KB** answers questions from it with numbered sources.

> **SharePoint app in three steps:** Entra admin centre → *App registrations* → *New registration*;
> *API permissions* → Microsoft Graph → *Application* → `Sites.Read.All` → *Grant admin consent*;
> *Certificates & secrets* → *New client secret*.

---

## 6. Your first run

- **Stories** shows your Jira work (`assignee = currentUser()` by default; any JQL works). Tick a
  story and **Test this** — or type a story key or a sentence in **New test run** on the dashboard.
- Leave *Limit to* empty and the orchestrator chooses; or pick the kinds yourself: UI flows, API,
  Exploratory, Regression, Accessibility, Performance, Visual, Security (passive), Firefox + WebKit,
  Roles & access.
- *Show the browser while testing* lets you watch the agents work.

The run page shows the pipeline live: **Plan → Environment gate → Tests → Quality → Review →
Follow-up**. Each result lists its criteria with the evidence behind them (screenshots, page text,
HTTP exchanges) and the knowledge-base sources its expectation came from. **Download report** gives a
self-contained HTML file; **JUnit XML** feeds CI.

### What comes back to you

Everything that needs a decision is a card in **Approvals**; nothing waits silently.

| Card | You decide |
|---|---|
| Not ready to test | test anyway, or clarify the story first |
| Drift: the KB says X, the app does Y | app is right (update the KB) · app is wrong (draft a bug) · business decision |
| Bug draft | file it in Jira (edit it first if you like) · duplicate · discard |
| Knowledge update / stale knowledge | add · reject (remembered) · re-verify · retire |
| Regression suite | add the passing cases |
| Baseline | adopt the first performance numbers or screenshot |
| Access matrix | save what each role was found to reach |

---

## 7. Keep it running

- **Regression suite** — re-run all cases, or *only those affected by code changed in the last N
  days*. A case that fails then passes on an automatic re-run is flaky; after three it is quarantined.
- **Story watcher** (Stories page) — test a story automatically when it reaches a status such as
  *Ready for QA*.
- **Schedules** — a nightly regression, a morning health check, the weekly team audit. They are fired
  by the app itself; turn on **System → Start QA Agent Team when I log in** so they keep running.
- **Insights** — release readiness per environment, results over time, how often the reviewer
  overturned a result, and which stories were tested where.
- **STOP everything** on the dashboard halts all work and refuses every write until you resume.

Optional, each set up from its page:

- **Test new builds automatically** — Setup → an environment → *deploy watcher*. Give a version URL,
  or leave it empty to fingerprint the web app's bundle names.
- **API contract** — Setup → an environment → *OpenAPI spec*; then pick *API contract* on a run.
- **Cross-user data** — on Users & roles, give each test user a *tenant* (their company or account);
  then pick *Cross-user data* on a run. Records readable across tenants fail.
- **Test data** — the Test data page. *Known test data*: records that already exist in each environment
  (a project id, a customer with an open job) that tests may use; a run that needs one you have not
  given asks for it on its page and keeps your answer here. *Recipes*: API calls that create a run's
  data and remove it afterwards; mark a recipe *Use in every run*, or pick recipes on the run form.
- **Record a flow** — click through a flow once in a recorded browser; approve it into the suite.
- **Release go/no-go** — pick a Jira fix version and an environment; download the PDF.
- **Compare environments** — the same pages and role on two environments, side by side.
- **Daily digest** — Schedules → *Daily digest*: Teams, Slack or email.
- **Automated tests** — Integrations → *Automation repository* (GitHub, GitLab, Bitbucket, Azure
  DevOps or any git server); then *Automate* on regression cases. Each test is proven (3 passes, and a
  failure when an assertion is broken) and arrives as a pull request you review. Needs Node.js.
- **Story reviews and bug re-tests** — Stories → *Review* / *Re-test*, or automatically from
  Integrations when stories or the team's bugs reach the statuses you list.
- **Server logs, emails, test management, languages, load** — all on the Integrations page.
- **Share the project** — Projects → *Share this project* downloads a bundle for a teammate;
  *Import a shared project* loads one. Passwords and tokens are never in it.

---

## 8. Bigger machines and other settings

`~/.oapw/projects/<id>/data/team/agents.toml` overrides the defaults:

```toml
[team]
max_parallel = 2            # work items at once (keep 1 on 8 GB)
judge_model = "qwen2.5:14b" # the reviewer, test designer and auditor

[agents.functional]
budget_s = 1500             # wall-clock limit per attempt
```

Everything the web page does is also on the command line: `qa-team team task ABC-1234 --env qa`,
`qa-team team board`, `qa-team team cards`, `qa-team team answer Q4 1`, `qa-team project list` — see
[qa-team.md](qa-team.md).

---

## 9. When something does not work

| Symptom | Cause and fix |
|---|---|
| Dashboard says *Ollama not running* | **System → Start Ollama**; if it says Ollama is not installed, install it from ollama.com, then Start. With a cloud provider and Voyage embeddings Ollama is not needed |
| A run's items are *blocked: model budget* | the run's or the month's budget was reached: raise it on **System → Cost and limits** and run again |
| *the key or sign-in was refused* | paste the provider's key again on **System → Model provider**, then **Test connection** |
| *Verify sign-in* stays on the login form | wrong password, MFA, or an unusual form: fill **Setup → How to sign in** |
| Every case is *blocked: environment issue* | the Smoke check failed: open its result to see which service or sign-in failed |
| Results are mostly *unverified* | the model was unsure or the evidence thin: add acceptance criteria to the story, or pull `qwen2.5:7b` |
| A connector fails its test | the message names the cause; tokens expire, so store a new one in the connector's form |
| A request was *blocked by policy* | intended: the environment's mode or a production host. See the run's *blocked requests* |
| The page looks stale after an update | refresh; the server sends fresh files on every start |

---

## How it fits together

![You ask for a test; the server starts the dispatcher, plain code that runs one QA agent at a time; agents call the local model only to plan and judge, read the knowledge base, and reach the application only through the policy guard; results pass an evidence gate, and decisions come back to you as cards](diagrams/architecture.svg)

More: [architecture and data flow](architecture-overview.md) · [QA team guide](qa-team.md) ·
[executive overview](index.html).
