# Running QA Agent Team on Azure

How to host the QA Agent Team web app on Azure, on the free tier where possible, so it
tests an application from Azure instead of from your laptop. Everything is created by
Bicep (`infra/azure/`) and deployed by two GitHub Actions workflows, each waiting for your
approval.

**Contents**

1. [How it fits together](#1-how-it-fits-together)
2. [What it costs](#2-what-it-costs)
3. [One-time setup](#3-one-time-setup)
4. [Using the app](#4-using-the-app)
5. [Secrets](#5-secrets)
6. [Shipping changes](#6-shipping-changes)
7. [Limits of the free size](#7-limits-of-the-free-size)
8. [Troubleshooting](#8-troubleshooting)
9. [Removing everything](#9-removing-everything)

---

## 1. How it fits together

```text
 You (browser) ──https──► <label>.<region>.cloudapp.azure.com     (ports 443 + 80 only, no SSH)
                              │
             ┌────────────────┴───────────────────────────────────────────────┐
             │ VM  vm-qateam  (Ubuntu 24.04, Docker, 4 GiB swap)               │
             │   oapw-caddy  HTTPS, Let's Encrypt certificate                  │
             │   oapw-app    QA Agent Team (login required) ─ Playwright/Chromium ──► app under test
             │               data: /srv/oapw/home (knowledge base, runs, evidence) │
             └──────┬──────────────────────────────┬───────────────────────────┘
                    │ managed identity             │
                    ▼                              ▼
        Key Vault kv-qateam-<xxxxx>        Azure OpenAI oai-qateam-<xxxxx>     Voyage AI (embeddings)
        every secret, read at start        deployments "strong" and "fast"
```

| Piece | What it does |
|---|---|
| `Dockerfile` | The app image: Playwright's Python image (Chromium + libraries) plus this package |
| `infra/azure/main.bicep` | Network, public IP with DNS name, VM, Key Vault, Azure OpenAI, budget |
| `infra/azure/main.bicepparam` | Sizes, models, budget: **edit this to change the setup** |
| `infra/azure/vm/` | What runs on the VM: setup, start, deploy and secret-loading scripts, Caddy, systemd unit |
| `infra/azure/scripts/github-oidc-setup.sh` | One time: resource group, deploy identity, GitHub Environment `azure` |
| `infra/azure/scripts/set-secret.sh` | Put a key or password into Key Vault and restart the app |
| `.github/workflows/azure-infra.yml` | **Azure infra**: what-if / deploy the Bicep (manual) |
| `.github/workflows/azure-deploy.yml` | **Azure deploy**: build the image, push it to GitHub Container Registry, restart the VM on it |

Why a VM and not App Service: the app keeps its knowledge base (ChromaDB and SQLite) on
local disk, needs Chromium's system libraries, runs as exactly one instance (its dispatcher
uses a lock file) and must stay on for schedules. App Service's storage is a network share
and its free plan allows 60 CPU minutes a day; Container Apps' free grant is about 50 vCPU
hours a month. A free-tier VM covers the whole month.

What stays as on a laptop: the same web pages, agents, policy guard (production hosts are
never tested), evidence and owner approvals. What changes: the agents think with **Azure
OpenAI** (Claude Code subagents need the MCP server on your machine, so they are a laptop
feature), and secrets come from **Key Vault** instead of the OS keyring.

## 2. What it costs

| Resource | Free account | After the free allowance |
|---|---|---|
| VM `Standard_B2ats_v2` (2 vCPU, 1 GiB) | 750 h/month: the whole month | pay as you go |
| OS disk 64 GiB Premium SSD (P6) | included | pay as you go |
| Public IP (Standard, static) | check your offer | a few £/$ a month |
| Key Vault | pennies (per 10,000 operations) | same |
| Azure OpenAI | **never free**: pay per token | same |
| Voyage AI embeddings | 200M free tokens per model | per token |
| GitHub Container Registry | free for public images | free |

The free allowances belong to Azure free accounts (one per customer, 12 months for some
services): check **Cost Management → Free services** in the portal for what your
subscription includes. The budget in `main.bicepparam` (default 10 in your billing
currency) e-mails `ALERT_EMAIL` at 50 %, 100 % and forecast 100 %. A budget only alerts; it
does not stop anything. Each Azure OpenAI deployment's `capacityK` (tokens per minute) is
the spend brake.

## 3. One-time setup

### 3.1 Before you start

- An Azure subscription where you are Owner (or Contributor + User Access Administrator)
  and may create app registrations in Entra ID.
- `az` and `gh` on your Mac, signed in (`az login`, `gh auth login`).
- A DNS label for the app, unique in the region, e.g. `my-qa-team`: the app will be at
  `https://my-qa-team.uksouth.cloudapp.azure.com`.
- Azure OpenAI models available in your region:

  ```bash
  az cognitiveservices model list -l uksouth --query "[].{model:model.name, version:model.version}" -o table
  ```

  Put the models you choose in `openAiDeployments` in `infra/azure/main.bicepparam`
  (one named `strong`, one named `fast`).

### 3.2 Bootstrap the deploy identity (~5 min)

```bash
infra/azure/scripts/github-oidc-setup.sh <subscription-id> <dns-label> uksouth
```

It creates `rg-qateam`, the app registration `github-qateam` (no password: GitHub signs in
with OIDC), its rights on that resource group only, and the GitHub Environment `azure`
with you as required reviewer and only the `azure/qa-agent-team` branch allowed to deploy.
It asks for an e-mail for budget alerts.

### 3.3 Create the infrastructure (~15 min)

Actions → **Azure infra** → Run workflow on `azure/qa-agent-team`:

1. action **what-if**, approve, and read the summary;
2. action **deploy**, approve. The summary lists the app URL, VM and Key Vault names.

The VM is set up by a run command: swap, Docker, the scripts in `infra/azure/vm/` and the
`oapw` service. The app itself starts on the first deploy.

### 3.4 First deploy (~15 min)

Actions → **Azure deploy** → Run workflow, approve the `deploy` job.

The first time, the build stops with "make the package public": the VM pulls the image
without credentials. GitHub → your profile → **Packages** → the package → **Package
settings** → **Change visibility** → **Public**, then re-run. The image holds only this
public repository's code.

To deploy automatically on every push to the Azure branch, set the repository variable
`AZURE_DEPLOY_ENABLED` to `true` (each deploy still waits for your approval).

### 3.5 Keys

```bash
infra/azure/scripts/set-secret.sh oapw:llm voyage          # Voyage AI key (knowledge base)
```

The Azure OpenAI key is already in Key Vault. Add your app's tokens and test-user passwords
the same way ([§5](#5-secrets)).

## 4. Using the app

1. **Set the password.** The first visit shows the setup page. Read the one-time setup code
   on the VM:

   ```bash
   az vm run-command invoke -g rg-qateam -n vm-qateam --command-id RunShellScript \
     --scripts "cat /srv/oapw/home/muse/setup-code.txt" --query "value[0].message" -o tsv
   ```

   Enter it and choose a password (10+ characters). The code works once; five wrong tries
   rotate it. Forgot the password: run `docker exec oapw-app qa-team web reset-password`
   through the same run command, then read the new code.
2. **System page.** The provider is already Azure OpenAI with the `strong` and `fast`
   deployments, and embeddings are Voyage. **Test connection** sends one tiny request.
3. **Project.** Create the project for the app you will test, exactly as on a laptop:
   test environments (never production; keep **production hosts** accurate), roles and
   personas, Jira/Confluence/code connectors, then build the knowledge base on the
   Knowledge page.
4. **Test.** Stories page → pick a story → **Test this**. Approve cards as usual; nothing is
   filed in Jira without you.

The app under test must be reachable from the internet (or from the VM's network). An app
behind a company VPN is not reachable from this VM.

## 5. Secrets

The app reads secrets through its `env+file` backend:

- **Key Vault** (preferred). At every start the VM reads each secret named
  `oapw-secret--<service>--<key>` with its managed identity and hands it to the app as
  `OAPW_SECRET__<SERVICE>__<KEY>`; the values stay in memory (`/run/oapw`, tmpfs). Set them
  with `set-secret.sh <service> <key>` (hidden input; it restarts the app):

  | Service | Key | What |
  |---|---|---|
  | `oapw:llm` | `voyage` | Voyage AI key |
  | `oapw:llm` | `azure_openai` | Azure OpenAI key (set by the infrastructure) |
  | `oapw:atlassian` | your Atlassian e-mail | Jira/Confluence API token |
  | `oapw:bitbucket` | your Bitbucket user | Bitbucket token |
  | `oapw:persona` | `<project>:<env>:<persona>` | a test user's password |
  | `oapw:connector` | `<project>:<connector>:<key>` | a knowledge connector's token |

  A secret that comes from Key Vault cannot be changed from the web pages.
- **On the VM** (`/srv/oapw/home/secrets.json`, mode 0600). What you type on the web pages
  (and the login's password hash) is stored here. Convenient, but it lives on the VM's
  disk: prefer Key Vault for tokens that reach other systems.

Nothing secret is in the repository, the image, GitHub, or the Bicep parameters.

## 6. Shipping changes

| Change | How |
|---|---|
| App code | Merge into `azure/qa-agent-team` → **Azure deploy** (automatic once `AZURE_DEPLOY_ENABLED=true`) → approve |
| VM size, models, budget, VM scripts | Edit `infra/azure/main.bicepparam` or `infra/azure/vm/*` → **Azure infra** what-if → deploy |
| A secret | `set-secret.sh` |
| Roll back | Re-run **Azure deploy** from the older commit (Actions → the older run → Re-run) |

The VM installs security updates itself (`AutomaticByPlatform`).

## 7. Limits of the free size

The free sizes have **1 GiB of memory**. With 4 GiB of swap the app runs, but:

- run one story at a time, with the browser hidden (the default);
- the first page loads of a run and big knowledge-base searches are slow;
- if tests time out, move up: `vmSize = 'Standard_B2s'` (4 GiB, paid) and run **Azure infra**.

`Standard_B2pts_v2` (Arm) is also free but needs an arm64 image: add `linux/arm64` to
`platforms` in `azure-deploy.yml` first.

## 8. Troubleshooting

Run commands on the VM with:

```bash
az vm run-command invoke -g rg-qateam -n vm-qateam --command-id RunShellScript \
  --scripts "<command>" --query "value[0].message" -o tsv
```

| Symptom | Check |
|---|---|
| Azure login fails in a workflow (`AADSTS700213`) | The federated credential's subject must match the job: `repo:<owner>/<repo>:environment:azure`. Re-run the setup script. |
| Deploy: "make the package public" | [§3.4](#34-first-deploy-15-min) |
| Deploy: app container not running | `journalctl -u oapw -n 80`; `docker logs oapw-app --tail 80` |
| Browser shows a certificate error | Let's Encrypt needs port 80 open and the DNS name resolving: `docker logs oapw-caddy --tail 50` |
| "no managed identity token" in the log | The VM's identity needs **Key Vault Secrets User** on the vault (set by the Bicep): re-run **Azure infra** deploy |
| A key typed on the System page has no effect | Key Vault has the same secret and wins: change it with `set-secret.sh` |
| Out of memory, runs very slow | `free -m`; see [§7](#7-limits-of-the-free-size) |
| Disk full | `df -h /`; `docker image prune -af`; old evidence under `/srv/oapw/home` |

## 9. Removing everything

```bash
az group delete --name rg-qateam
```

Key Vault stays soft-deleted for 7 days (its name is reserved until then). Delete the app
registration `github-qateam` in Entra ID and the GitHub Environment `azure` if you are done.
