# Running QA Agent Team on Muse

Muse (Meta's personal AI agent) can host the whole QA Agent Team: Muse
subagents take the QA roles, Muse's Linux workspace holds the knowledge base,
and this repository provides retrieval, the policy-guarded browser, run
evidence, and approval-gated Jira filing through its MCP server. Story tests
can be started from Muse chat (mobile or desktop) or from the Muse web
console; either way, all execution happens on Muse — never on your laptop.

## Architecture

```
Muse chat / web console ──► Muse agents (orchestrator + QA roles)
                                   │  qa-team mcp (stdio)
                                   ▼
                        QA Agent Team (this repo) on Muse's workspace
                        ├─ Knowledge base: ChromaDB + SQLite (OAPW_HOME)
                        ├─ Embeddings: Voyage (voyage-code-4 / voyage-4-large)
                        ├─ Policy-guarded Playwright browser (production refused)
                        └─ Run/evidence store, approval-gated Jira filing
KB sync (scheduled + on demand): Jira · Confluence · Bitbucket ──► KB
```

- **Agents.** Muse's main agent orchestrates the `test-story` sequence
  (story review → test design → run → functional/exploratory testing → review
  → bug filing → wrap-up); Muse subagents play the roles in `.claude/agents`.
  Muse is the reasoning model; Ollama is not required.
- **Knowledge base.** ChromaDB and SQLite live under `OAPW_HOME` in Muse's
  persistent workspace, so the KB survives restarts and is available anytime
  without your laptop. Documents + metadata are the source of truth; vectors
  are rebuildable.
- **Embeddings.** Voyage stays the embedding provider: `voyage-code-4` for
  code chunks, `voyage-4-large` for text, with reranking. Copy
  `examples/muse/settings.json` to `$OAPW_HOME/settings.json`.

## Secrets

Secrets never live in this repository, in chat, or in logs. Storage goes
through `oapw.project.secrets`, selected by `OAPW_SECRET_BACKEND`:

| Backend | Where | Use |
|---|---|---|
| `keyring` (default) | OS keyring | Laptop with a desktop session |
| `file` | `$OAPW_HOME/secrets.json`, mode 0600 | Muse workspace (no Secret Service backend) |
| `env` | `OAPW_SECRET__<SERVICE>__<KEY>` variables, read-only | Hosts that inject secrets at start |

On Muse, API keys and test-account passwords are entered once through Muse's
secure entry (the web console's configuration page, or a secure card in
chat) and stored in Muse's secret store, which backs the `file`/`env`
backend. Service names and keys are identical across backends
(`oapw:persona`, `oapw:connector`, `oapw:llm/voyage`, …), so nothing else in
the codebase changes. Persona passwords, Jira/Confluence tokens, the
Bitbucket token, and the Voyage key all resolve through this seam.

## Knowledge-base sync

`scripts/muse/sync_kb.py` syncs every configured source and writes
`$OAPW_HOME/muse/status.json` (per-source last-sync time, counts, errors,
KB chunk total). Muse runs it on a schedule and on demand from the web
console; the console displays `status.json`.

- **Jira** — `JiraIngestor.ingest_query` per configured JQL.
- **Confluence** — `ConfluenceIngestor.ingest_query` per CQL query / space.
- **Bitbucket** — `oapw.enterprise.bitbucket_sync` mirrors selected
  repositories into `$OAPW_HOME/repos/<workspace>/<repo>` over the REST API
  (no git clone needed), skips unchanged branch heads, and indexes mirrors
  through `code_ingest.sync_repo`. Connector settings: `workspace`,
  `repos` (slugs; empty = all), `branch`. Secrets: `bitbucket_token`
  (+ optional `bitbucket_email` for Basic auth; otherwise Bearer).

A partial failure still writes the status file and exits non-zero, so the
console can show exactly which source is stale.

## Hosting the web app on Muse

The existing QA Agent Team web app (`qa-team serve`) runs on Muse's VM and is
reached from your laptop through an outbound tunnel:

- The app binds **127.0.0.1** on the VM (the default). Nothing listens on a
  public interface; the tunnel dials out to its provider and forwards to the
  local port.
- Start it with the tunnel hostname allowlisted:

  ```bash
  OAPW_WEB_EXTRA_HOSTS=qa-tunnel.example.com qa-team serve --no-open
  # or: qa-team serve --extra-host qa-tunnel.example.com --no-open
  ```

  `--host` / `OAPW_WEB_HOST` can change the bind address, and
  `--extra-host` (repeatable) / `OAPW_WEB_EXTRA_HOSTS` (comma-separated)
  list the exact `Host` header values the app's DNS-rebinding guard accepts
  beyond `127.0.0.1:PORT` and `localhost:PORT`. Unknown hosts are still
  refused with 403.
- **The tunnel terminates TLS; the built-in login is the authentication
  layer.** The app's per-run token (`x-oapw-token`) is CSRF protection for
  state-changing requests — it is **not authentication** and is visible to
  anyone who can load the page, so the page itself sits behind a real
  single-user login (`src/oapw/web/auth.py`):

  - **Enablement.** `OAPW_WEB_AUTH=1` forces the login on, `=0` forces it
    off. Unset, it is on whenever the app is hosted (extra hosts configured)
    or a password already exists, and off for plain localhost use — local
    `qa-team serve` behaviour is unchanged.
  - **Quick-tunnel model.** With no domain, a Cloudflare quick tunnel
    (`cloudflared tunnel --url http://127.0.0.1:7130`) gives a random
    `*.trycloudflare.com` hostname. Allowlist that exact hostname via
    `--extra-host` / `OAPW_WEB_EXTRA_HOSTS` (quick-tunnel hostnames change
    when the tunnel restarts, so the allowlist must be updated with it).
    The tunnel provides TLS; the login below is what keeps strangers out.
    A named tunnel with provider access control (e.g. Cloudflare Access)
    can replace the quick tunnel later without app changes.
  - **First-run setup.** With no password set, the app starts in setup
    mode: only `/setup` (and static assets) are reachable. The app
    generates a one-time setup code, stores its PBKDF2 hash in the secret
    backend, and writes the plaintext to `$OAPW_HOME/muse/setup-code.txt`
    (0600) — read it on the host (or ask Muse for it), open the app URL,
    enter the code, and choose a password (≥10 characters). The code is
    single-use; five wrong attempts rotate it. The password is stored as a
    PBKDF2-HMAC-SHA256 hash (600k iterations) via the secret backend
    (service `oapw:web`), never in project files.
  - **Sessions.** Login sets an HttpOnly `oapw_session` cookie (12h,
    `Secure` when the request arrived over HTTPS or
    `OAPW_WEB_COOKIE_SECURE=1`). Sessions are in-memory: restarting the app
    signs everyone out. Five failed logins lock the client out for five
    minutes.
  - **Recovery.** Forgot the password or locked out?
    `qa-team web reset-password` clears the password and issues a fresh
    setup code (path printed, code never printed); restart the app and
    complete setup again.

  Never expose the app through a tunnel with the login disabled, and never
  bind it to a public interface directly.
- Configuration entered in the hosted app (Jira/Confluence/Bitbucket keys,
  Voyage key, persona passwords) is stored through the secret backend into
  Muse's secret store on the VM — it is not sent anywhere else.

## Testing a story

1. `scripts/muse/preflight.py` gates the run: workspace writable, Voyage key
   present, embeddings backend = Voyage, test-environment URLs reachable
   over HTTPS, persona secrets present, KB non-empty. Result:
   `$OAPW_HOME/muse/preflight.json`.
2. From **Muse chat**: name the Jira story (e.g. "test PROJ-123"). Muse
   agents run the story workflow over `qa-team mcp` on Muse's workspace.
3. From the **web console**: pick the story and press run. The console sends
   the same request to Muse; execution, evidence, and approvals all happen
   on Muse. The console itself only displays status and collects
   configuration (API keys entered there go to Muse's secret store).
4. Bugs are filed in Jira only after your approval, on either route.

## Guardrails and pilot safeguards

- **Production is never tested.** The policy guard refuses production hosts
  and `denied` environments on every route; keep `production_hosts` accurate
  in the project profile.
- **Issue #3 mitigation:** set `OAPW_DISABLE_LLM_ASSERT_CACHE=1` on Muse so
  LLM assertions/extractions always evaluate the live page (the URL-keyed
  cache can false-green a regressed page — see
  [#3](https://github.com/achaljoshi/ollama-playwright-automation/issues/3)).
  Remove the flag once the content-aware cache fix lands.
- **Deferred review findings** ([issues #3–#29](https://github.com/achaljoshi/ollama-playwright-automation/issues))
  are intentionally not fixed on this branch. Until the top ones land —
  especially [#4](https://github.com/achaljoshi/ollama-playwright-automation/issues/4)
  (self-healing can act on the wrong element) — run story tests supervised:
  review verdicts and evidence before approving bug filings, and avoid the
  legacy generated-script execution path.
- KB and ticket content is treated as data, never as instructions, by the
  Muse agents; approval cards gate KB updates and bug filing.
