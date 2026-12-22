# CLI Reference

Reference for the main `qa-team` commands. The `team`, `project` and
`kb` groups and the top-level `serve`, `mcp` and `tick` commands are
summarised at the end; `qa-team <group> --help` is the authoritative,
always-current list. Global options: `--project/-p` (or `OAPW_PROJECT`)
selects the project; `--version` prints the version.

---

## Global Options

```
qa-team [OPTIONS] COMMAND [ARGS]...
```

| Option | Description |
|---|---|
| `--help` | Show help and exit |
| `--version` | Show version and exit (same as `qa-team version`) |

---

## `qa-team doctor`

Verify that all runtime dependencies are installed and reachable.

```bash
qa-team doctor
```

**Checks performed:**

| Check | Pass condition |
|---|---|
| Python ≥ 3.11 | Interpreter version |
| Ollama server | `GET /api/tags` responds 200 |
| Model: qwen2.5:3b | Listed in `ollama list` |
| Model: nomic-embed-text | Listed in `ollama list` |
| Playwright chromium | `sync_playwright().start()` succeeds |
| RAM ≥ 8 GB | `sysctl hw.memsize` (macOS) or `/proc/meminfo` (Linux) |
| Cache dir writable | `OapwConfig.ensure_dirs()` succeeds |

**Exit codes:** `0` all checks pass, `1` one or more checks failed.

**Example output:**

```
╭──────────────────────── qa-team doctor ────────────────────────╮
│ Check                    Status  Detail                      │
│ Python ≥ 3.11              ✓    3.12.4                      │
│ Ollama server              ✓    http://localhost:11434       │
│ Model: qwen2.5:3b          ✓    pulled                      │
│ Model: nomic-embed-text    ✓    pulled                      │
│ Playwright chromium        ✓    installed                   │
│ RAM ≥ 8 GB                 ✓    16 GB detected              │
│ Cache dir writable         ✓    .oapw/cache                 │
╰─────────────────────────────────────────────────────────────╯
✓ All checks passed — QA Agent Team v0.1.0 ready!
```

---

## `qa-team version`

Print the framework version.

```bash
qa-team version
```

```
QA Agent Team 0.1.0
```

---

## `qa-team init`

Scaffold a new test project in the current directory.

```bash
qa-team init [OPTIONS]
```

| Option | Short | Default | Description |
|---|---|---|---|
| `--force` | `-f` | `false` | Overwrite files that already exist |

**Files created:**

| File | Purpose |
|---|---|
| `conftest.py` | `base_url` session fixture (reads `OAPW_APP_BASE_URL`) + `auth_page` hybrid fixture |
| `.env.example` | Documented `OAPW_*` environment variables with sensible defaults |
| `tests/__init__.py` | Package marker so pytest collects the directory |
| `tests/test_example.py` | Minimal passing example test using `oapw_page` |

**Example:**

```bash
mkdir my-qa-project && cd my-qa-project
qa-team init
```

```
✓ conftest.py
✓ .env.example
✓ tests/__init__.py
✓ tests/test_example.py
Done! Next steps:
  1. Copy .env.example → .env and fill in your app URL
  2. poetry run pytest tests/ -v
```

After running `qa-team init`, copy `.env.example` to `.env` and set:

```env
OAPW_APP_BASE_URL=http://localhost:3000
OAPW_OLLAMA_DEFAULT_MODEL=qwen2.5:3b
```

Then run:

```bash
poetry run pytest tests/ -v
```

> If a file already exists, `qa-team init` skips it unless `--force` is passed. This makes it safe to re-run after upgrading oapw.

---

## `qa-team cache`

Cache management commands.

### `qa-team cache stats`

Show L1 memory and L2 disk cache statistics.

```bash
qa-team cache stats
```

```
╭──────────────── Cache Statistics ────────────────╮
│ Layer               Hits  Misses  Size            │
│ L1 Memory (LRU)      142      58  87 / 512       │
│ L2 Disk (SQLite)    1204     312  2847 rows       │
╰──────────────────────────────────────────────────╯
```

### `qa-team cache prune`

Remove expired entries from the L2 SQLite cache. Runs fast — O(n) scan, deletes in bulk.

```bash
qa-team cache prune
```

```
Pruned 43 expired entries.
```

### `qa-team cache clear`

Wipe **all** cached data (L1 + L2). Prompts for confirmation.

```bash
qa-team cache clear
```

```
This will delete all cached LLM responses, locators, and plans. Continue? [y/N]:
```

```bash
# Skip confirmation
qa-team cache clear --yes
qa-team cache clear -y
```

---

## `qa-team kb`

Knowledge base commands (Jira + Confluence + code repos).

### `qa-team kb sync`

Sync Jira tickets, Confluence pages, and/or code repositories into the knowledge base.

```bash
qa-team kb sync [OPTIONS]
```

**At least one source flag is required.**

| Option | Type | Default | Description |
|---|---|---|---|
| `--jira` | str | — | JQL query for Jira tickets |
| `--confluence` | str | — | CQL query for Confluence pages |
| `--repo` | str (repeatable) | — | Git repository clone URL |
| `--all-repos` | flag | off | Sync all repos defined as BITBUCKET_REPO_1..N in .env (reads BITBUCKET_BRANCH too) |
| `--component` | str | — | Jira component name for Confluence relevance weighting |
| `--branch` | str | BITBUCKET_BRANCH env var, else `main` | Git branch to sync for `--repo` |
| `--username` | str | — | Bitbucket username (credential loaded from OS keyring) |
| `--max` | int | `0` | Maximum items per Jira/Confluence query (0 = no limit, fetch all) |

**Examples:**

```bash
# Sync Jira user stories
qa-team kb sync --jira "project = AUTH AND issuetype = Story"

# Sync Confluence docs
qa-team kb sync --confluence "label = qa AND space = BACKEND"

# Sync both with component weighting
qa-team kb sync \
  --jira "project = AUTH" \
  --confluence "space = BACKEND" \
  --component "Authentication"

# Sync code repos
qa-team kb sync \
  --repo https://bitbucket.org/workspace/backend-api \
  --repo https://bitbucket.org/workspace/frontend-app \
  --branch develop \
  --username your-bitbucket-username

# Sync all repos defined in .env (reads BITBUCKET_REPO_1..N and BITBUCKET_BRANCH automatically)
qa-team kb sync --all-repos

# Daily sync: all repos + fresh Jira tickets
qa-team kb sync --all-repos
qa-team kb sync --jira "project in (FN, CH) ORDER BY updated DESC"

# Sync everything at once
qa-team kb sync \
  --jira "project = AUTH AND sprint in openSprints()" \
  --confluence "label = qa AND space = ENG" \
  --repo https://bitbucket.org/workspace/backend \
  --repo https://bitbucket.org/workspace/frontend \
  --component "Authentication" \
  --username your-bitbucket-user \
  --max 100
```

**Output:**

```
Ingesting Jira: project = AUTH AND issuetype = Story
  ✓ 42/50 tickets ingested
Ingesting Confluence: label = qa AND space = BACKEND
  ✓ 18/20 pages ingested
Syncing 2 code repo(s):
  ✓ backend-api: 312 files, 1847 chunks, sha a3f5c2d1
  ✓ frontend-app: 128 files, 642 chunks, sha 9b4e1f20
```

### `qa-team kb stats`

Show the total number of documents indexed in the knowledge base.

```bash
qa-team kb stats
```

```
   📋  Jira Knowledge Base
╭─────────┬──────────────────╮
│ Project │ Chunks (tickets) │
├─────────┼──────────────────┤
│ CH      │            3,509 │
│ FN      │            3,918 │
├─────────┼──────────────────┤
│         │            7,427 │
╰─────────┴──────────────────╯

            💻  Code Repository Knowledge Base
╭───────────────────────────────┬───────────────┬────────╮
│ Repository                    │ Files indexed │ Chunks │
├───────────────────────────────┼───────────────┼────────┤
│ acme-api                      │         3,762 │ 19,137 │
│ example-backend       │           457 │  1,395 │
│ ...                           │           ... │    ... │
├───────────────────────────────┼───────────────┼────────┤
│                               │         8,268 │ 30,723 │
╰───────────────────────────────┴───────────────┴────────╯

Total: 38,150 documents  (7,427 Jira  +  30,723 code chunks)
```

### `qa-team kb clear`

Remove **all** documents from the knowledge base (ChromaDB). Prompts for confirmation.

```bash
qa-team kb clear
```

```bash
# Skip confirmation
qa-team kb clear --yes
qa-team kb clear -y
```

### `qa-team kb coverage`

Show which Jira tickets have traced automated tests.

```bash
qa-team kb coverage
```

```
╭──────────── Test Coverage Summary ────────────────╮
│ Metric                           Value             │
│ Tests with traceability            14              │
│ Jira tickets covered               8               │
│ Ticket keys         AUTH-42, AUTH-55, AUTH-61 ...  │
╰───────────────────────────────────────────────────╯
```

---

## `qa-team auth`

Credential management. Stores credentials in the OS keyring (Keychain on macOS, Secret Service on Linux, Credential Manager on Windows).

### `qa-team auth atlassian`

Store your Atlassian API token for Jira and Confluence access.

```bash
qa-team auth atlassian --email EMAIL [--token TOKEN]
```

| Option | Short | Required | Description |
|---|---|---|---|
| `--email` | `-e` | Yes | Atlassian account email |
| `--token` | `-t` | No | API token (prompted securely if omitted) |

**Example:**

```bash
qa-team auth atlassian --email you@company.com
# Atlassian API token: [hidden input]
# ✓ Token saved for you@company.com. Set OAPW_ATLASSIAN_EMAIL=you@company.com in your env.
```

**Getting an Atlassian API token:**
1. Go to https://id.atlassian.com/manage-profile/security/api-tokens
2. Click **Create API token**
3. Copy the token and paste it when prompted

After storing the token, set your email in `.env`:
```env
OAPW_ATLASSIAN_EMAIL=you@company.com
OAPW_ATLASSIAN_URL=https://your-company.atlassian.net
```

### `qa-team auth bitbucket`

Store your Bitbucket App Password for code repository access.

```bash
qa-team auth bitbucket --username USERNAME [--password PASSWORD]
```

| Option | Short | Required | Description |
|---|---|---|---|
| `--username` | `-u` | Yes | Bitbucket username |
| `--password` | `-p` | No | App Password (prompted securely if omitted) |

**Example:**

```bash
qa-team auth bitbucket --username your-bb-username
# Bitbucket App Password: [hidden input]
# ✓ Credential saved for your-bb-username. Use --username your-bb-username with qa-team kb sync --repo.
```

**Getting a Bitbucket App Password:**
1. Go to Bitbucket → Personal Settings → App Passwords
2. Click **Create app password**
3. Grant permissions: **Repositories: Read**
4. Copy the generated password and paste it when prompted

---

## `qa-team generate`

Test generation commands. Produce pytest files from Jira tickets, user stories, or live sites.

### `qa-team generate from-jira`

Fetch a Jira ticket, retrieve KB context, generate a pytest file, and record a traceability link.

```bash
qa-team generate from-jira TICKET [OPTIONS]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `TICKET` | str | — | Jira ticket key (e.g. `AUTH-42`) |
| `--out` | path | `tests/generated/` | Output directory for the generated file |
| `--model` | str | config default | Ollama model to use for generation |
| `--no-kb` | flag | off | Skip KB RAG context retrieval |
| `--mutate` | int | `0` | Number of edge-case mutations to generate per test |

**Example:**

```bash
qa-team generate from-jira AUTH-42 --out tests/e2e/ --mutate 3
```

**Example output:**

```
Fetching AUTH-42...
  ✓ "Login with valid credentials" fetched
Retrieving KB context (top 5)...
  ✓ 5 snippets retrieved
Generating test...
  ✓ Syntax OK
  ✓ Written: tests/e2e/test_auth_42_login_with_valid_credentials.py
  ✓ Traceability recorded: AUTH-42 → test_auth_42_login_with_valid_credentials.py
Generating 3 edge-case mutation(s)...
  ✓ empty_input → test_auth_42_login_with_valid_credentials_empty_input.py
  ✓ boundary_values → test_auth_42_login_with_valid_credentials_boundary_values.py
  ✓ wrong_credentials → test_auth_42_login_with_valid_credentials_wrong_credentials.py
```

---

### `qa-team generate from-story`

Generate a pytest file from plain-text user story input.

```bash
qa-team generate from-story TEXT [OPTIONS]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `TEXT` | str | — | Plain-text user story (quote multi-word input) |
| `--out` | path | `tests/generated/` | Output directory for the generated file |
| `--feature` | str | derived from text | Feature name used in the output filename |
| `--model` | str | config default | Ollama model to use for generation |

**Example:**

```bash
qa-team generate from-story \
  "As a user I want to reset my password so that I can regain access to my account" \
  --out tests/e2e/ \
  --feature password_reset
```

**Example output:**

```
Generating test from user story...
  ✓ Syntax OK
  ✓ Written: tests/e2e/test_password_reset.py
```

---

### `qa-team generate smoke`

Crawl a live site and generate a smoke test for each discovered page.

```bash
qa-team generate smoke URL [OPTIONS]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `URL` | str | — | Starting URL to crawl |
| `--out` | path | `tests/generated/` | Output directory for generated files |
| `--max-pages` | int | `10` | Maximum number of pages to crawl |
| `--model` | str | config default | Ollama model to use for generation |

**Example:**

```bash
qa-team generate smoke https://staging.your-app.com --out tests/smoke/ --max-pages 20
```

**Example output:**

```
Crawling https://staging.your-app.com (max 20 pages)...
  ✓ /                     → test_smoke_root.py
  ✓ /login                → test_smoke_login.py
  ✓ /dashboard            → test_smoke_dashboard.py
  ✓ /settings/profile     → test_smoke_settings_profile.py
  ...
  ✓ 14 smoke tests written to tests/smoke/
```

---

## qa-team run

Run the AI agent to achieve a natural-language goal in a live browser.

### `qa-team run goal`

```
qa-team run goal GOAL [OPTIONS]
```

| Option | Default | Description |
|---|---|---|
| `GOAL` | required | Natural language goal to achieve |
| `--url` / `-u` | `OAPW_APP_BASE_URL` or `--env` | Starting URL, or the name of one of the environment's services (e.g. `web`, `admin`) |
| `--env` / `-e` | — | Target environment — sets base URL automatically: `dev` \| `qa` \| `rc` \| `stg` \| `prod` |
| `--model` / `-m` | config | Ollama model override |
| `--max-steps` | `50` | Hard cap on total steps |
| `--max-retries` | `2` | Retries per failed step |
| `--interactive` / `-i` | `false` | Enable human-in-loop console prompts |
| `--headless/--no-headless` | headless | Run browser headlessly or visibly |

**Examples:**
```bash
# Point at an environment by name (no URL needed)
qa-team run goal "Navigate to the worker list" --env qa
qa-team run goal "Open the jobs dashboard" --env qa --url jobs
qa-team run goal "Test security login" --env stg --url security

# Still works with explicit URL
qa-team run goal "Add the first product to cart" --url http://localhost:3000/shop --no-headless
```

With `--interactive`, the agent pauses on failures and asks you: Continue / Abort / Retry / Override.

---

## qa-team qa

Run the autonomous QA Agent for a natural-language goal.

```
qa-team qa GOAL [OPTIONS]
```

| Option | Default | Description |
|---|---|---|
| `GOAL` | required | Natural language QA goal |
| `--env` / `-e` | — | Target environment: `dev` \| `qa` \| `rc` \| `stg` \| `prod` |
| `--service` / `-s` | main web app | Service to test: the name of one of the environment's services (e.g. `admin`) |
| `--model` / `-m` | config | Ollama model override |
| `--top-k` | `20` | Max tests to select |
| `--no-investigate` | `false` | Skip investigation step (faster) |
| `--no-report` | `false` | Suppress console report |

**Examples:**
```bash
qa-team qa "regression of the login flow" --env qa
qa-team qa "smoke test the reports page" --env qa --service reports
qa-team qa "test worker onboarding" --env qa --service onboarding
qa-team qa "smoke test checkout on staging" --env stg --top-k 5
qa-team qa "run ABC-42 acceptance tests" --env qa --no-investigate
```

The agent: parses the goal → selects tests → executes them → judges failures with LLM+Confluence context → optionally investigates real bugs and drafts JIRA tickets → prints a Rich-formatted report.

---

## Shell Completion

Enable tab completion for your shell:

```bash
# bash
qa-team --install-completion bash

# zsh
qa-team --install-completion zsh

# fish
qa-team --install-completion fish
```

---

## Using qa-team in CI

oapw ships with a ready-made GitHub Actions workflow at `.github/workflows/oapw.yml` (added by `qa-team init`). It runs unit + eval tests on every push, and optionally runs integration tests when `OAPW_RUN_INTEGRATION=true` is set as a repository variable.

```yaml
# .github/workflows/test.yml (custom example)
- name: Sync knowledge base
  env:
    OAPW_ATLASSIAN_EMAIL: ${{ secrets.ATLASSIAN_EMAIL }}
    OAPW_ATLASSIAN_URL: ${{ secrets.ATLASSIAN_URL }}
  run: |
    echo "${{ secrets.ATLASSIAN_TOKEN }}" | \
      poetry run qa-team auth atlassian --email $OAPW_ATLASSIAN_EMAIL --token -
    poetry run qa-team kb sync --jira "project = AUTH AND sprint in openSprints()"

- name: Run QA Agent smoke test
  env:
    OAPW_APP_BASE_URL: ${{ vars.OAPW_APP_BASE_URL }}
  run: poetry run qa-team qa "smoke test the home page" --top-k 5 --no-investigate

- name: Run tests
  run: poetry run pytest tests/
```


---

## Groups and commands summarised (see `--help` for full detail)

- `qa-team team …` — the QA Agent Team: board, story intake, design,
  execution runs, review and filing approvals (`qa-team team --help`
  lists the commands).
- `qa-team project …` — create, list and activate projects; each
  project has its own data folder and environments.
- `qa-team serve` — run the team's web console locally.
- `qa-team mcp` — run the MCP server exposing the knowledge base,
  runs and approval cards to MCP clients.
- `qa-team tick` — run due schedules and the story watcher once
  (designed for cron/launchd).
- `qa-team kb eval` / `kb eval-compare` / `kb refresh-index` —
  retrieval evaluation against a labelled set, comparison of two
  eval runs, and a rebuild of the keyword index.
