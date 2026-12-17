# Muse runtime scripts

These scripts run QA Agent Team on Muse (Meta's personal AI agent) instead of
a laptop. Muse provides the agents (subagents in the QA roles), the computer
(a Linux workspace), scheduling, approvals in chat, and a hosted web console.
This repository provides the knowledge base, the policy-guarded browser, run
evidence, and approval-gated Jira filing through its MCP server (`qa-team mcp`).

## Runtime layout on Muse

- `OAPW_HOME` points at a folder in Muse's persistent workspace. It holds
  `projects/<slug>/project.toml`, the ChromaDB + SQLite knowledge base under
  each project's data folder, Bitbucket mirrors under `repos/`, and Muse
  status files under `muse/`.
- `OAPW_SECRET_BACKEND=file` (or `env`): secrets live in Muse's secret store,
  never in this repository, chat, or logs. See `docs/muse-integration.md`.
- Embeddings: Voyage (`voyage-code-4` + `voyage-4-large`) via
  `examples/muse/settings.json`.
- `OAPW_DISABLE_LLM_ASSERT_CACHE=1`: pilot safeguard for issue #3 until the
  content-aware cache fix lands.

## Scripts

- `sync_kb.py` — syncs Jira (configured JQL), Confluence (CQL/spaces) and
  Bitbucket (REST mirrors) into the knowledge base and writes
  `$OAPW_HOME/muse/status.json`. Muse runs it on a schedule and on demand
  from the web console. Exit code is non-zero on partial failure; the status
  file is still written.
- `preflight.py` — the gate before any story run: workspace writable, Voyage
  key present, test environments reachable over HTTPS, persona secrets
  present, KB non-empty. Writes `$OAPW_HOME/muse/preflight.json`.

## Story testing

A story can be started from Muse chat (mobile or desktop) or from the Muse
web console. Both routes execute on Muse: Muse agents drive `qa-team mcp`
(story context → test design → policy-guarded browser runs → review →
approval-gated bug filing). The web console only displays status
(`status.json`, `preflight.json`, run evidence) and collects configuration;
no testing runs on the laptop. Production environments stay refused by the
policy guard on every route.
