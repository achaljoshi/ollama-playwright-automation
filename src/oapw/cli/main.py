"""qa-team CLI — QA Agent Team commands (the web app, `qa-team serve`, does everything else)."""

from __future__ import annotations

import asyncio
import platform
import subprocess
import sys
from pathlib import Path

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from oapw import __version__

app = typer.Typer(
    name="qa-team",
    help="QA Agent Team: AI agents that test web applications. Start the web app with `qa-team serve`.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
console = Console()

# ── Sub-app groups ────────────────────────────────────────────────────────────
cache_app = typer.Typer(name="cache", help="Cache management commands", no_args_is_help=True)
kb_app = typer.Typer(name="kb", help="Knowledge base commands (Jira + Confluence)", no_args_is_help=True)
auth_app = typer.Typer(name="auth", help="Credential management", no_args_is_help=True)
generate_app = typer.Typer(name="generate", help="Test generation commands", no_args_is_help=True)
run_app = typer.Typer(name="run", help="Run the AI agent against a live browser", no_args_is_help=True)
app.add_typer(cache_app)
app.add_typer(kb_app)
app.add_typer(auth_app)
app.add_typer(generate_app)
app.add_typer(run_app)

from oapw.cli.project_cmd import project_app, serve, web_app  # noqa: E402
from oapw.cli.team import team_app, team_tick  # noqa: E402  (QA agent team)

app.add_typer(team_app)
app.add_typer(project_app)
app.add_typer(web_app)
app.command("serve")(serve)
app.command("tick")(team_tick)   # `qa-team tick`: due schedules + story watcher (cron/launchd)


def _version_callback(value: bool) -> None:
    if value:
        from oapw import __version__
        console.print(__version__)
        raise typer.Exit()


@app.callback()
def _select_project(
    project: str | None = typer.Option(
        None, "--project", "-p", envvar="OAPW_PROJECT",
        help="Project to work on (default: the active one, see `qa-team project list`)",
    ),
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="Show version and exit",
    ),
) -> None:
    """Point every command at a project's data folder and environments."""
    import os

    from oapw import project as projects

    slug = project or ("" if os.environ.get("OAPW_DATA_DIR") else projects.active_slug())
    if slug:
        try:
            projects.activate(slug)
        except projects.ProjectError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2) from exc


# ── doctor ────────────────────────────────────────────────────────────────────

@app.command("mcp")
def mcp() -> None:
    """Serve the knowledge base and approvals to Claude Code over MCP (stdio). Started by .mcp.json."""
    import os

    from oapw import mcp_server

    # stdout carries the protocol only: anything else a library prints goes to stderr.
    protocol = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def write(text: str) -> None:
        protocol.write(text + "\n")
        protocol.flush()

    asyncio.run(mcp_server.serve(write=write))


@app.command()
def doctor() -> None:
    """Verify that all runtime dependencies are installed and reachable."""
    asyncio.run(_doctor())


async def _doctor() -> None:
    from oapw.core.config import get_config
    from oapw.core.ollama_client import get_ollama_client

    cfg = get_config()
    checks: list[tuple[str, bool, str]] = []

    # Python version
    py_ok = sys.version_info >= (3, 11)
    checks.append(("Python ≥ 3.11", py_ok, platform.python_version()))

    # Ollama reachable
    client = get_ollama_client()
    ollama_ok = await client.is_running()
    checks.append(("Ollama server", ollama_ok, cfg.ollama_base_url))

    # Required models
    if ollama_ok:
        models = await client.list_models()
        for model in [cfg.ollama_default_model, cfg.ollama_embed_model]:
            present = any(m.startswith(model.split(":")[0]) for m in models)
            checks.append((f"Model: {model}", present, "pulled" if present else "run: ollama pull " + model))
    else:
        checks.append((f"Model: {cfg.ollama_default_model}", False, "Ollama not running"))
        checks.append((f"Model: {cfg.ollama_embed_model}", False, "Ollama not running"))

    # Playwright browsers
    pw_ok = _check_playwright()
    checks.append(("Playwright chromium", pw_ok, "installed" if pw_ok else "run: playwright install chromium"))

    # RAM estimate
    ram_gb = _get_ram_gb()
    ram_ok = ram_gb >= 8
    checks.append(("RAM ≥ 8 GB", ram_ok, f"{ram_gb} GB detected"))

    # Cache dir writable
    try:
        cfg.ensure_dirs()
        dir_ok = True
        dir_msg = str(cfg.data_dir)
    except Exception as e:
        dir_ok = False
        dir_msg = str(e)
    checks.append(("Cache dir writable", dir_ok, dir_msg))

    _render_checks(checks)

    all_pass = all(ok for _, ok, _ in checks)
    if all_pass:
        console.print(Panel(f"[bold green]✓ All checks passed — QA Agent Team v{__version__} ready![/]", box=box.ROUNDED))
    else:
        failed = sum(1 for _, ok, _ in checks if not ok)
        console.print(Panel(f"[bold yellow]{failed} check(s) need attention — see table above.[/]", box=box.ROUNDED))
        raise typer.Exit(1)


def _render_checks(checks: list[tuple[str, bool, str]]) -> None:
    table = Table(title="qa-team doctor", box=box.ROUNDED, show_header=True)
    table.add_column("Check", style="bold")
    table.add_column("Status", justify="center")
    table.add_column("Detail")
    for name, ok, detail in checks:
        status = "[green]✓[/]" if ok else "[red]✗[/]"
        table.add_row(name, status, detail)
    console.print(table)


def _check_playwright() -> bool:
    try:
        result = subprocess.run(
            ["python", "-c", "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); p.stop()"],
            capture_output=True, timeout=10
        )
        return result.returncode == 0
    except Exception:
        return False


def _get_ram_gb() -> int:
    try:
        if platform.system() == "Darwin":
            result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5
            )
            return int(result.stdout.strip()) // (1024 ** 3)
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    kb = int(line.split()[1])
                    return kb // (1024 ** 2)
    except Exception:
        pass
    return 0


# ── cache sub-commands ────────────────────────────────────────────────────────

@cache_app.command("stats")
def cache_stats() -> None:
    """Show cache hit rates and sizes."""
    from oapw.cache.manager import get_cache
    stats = get_cache().stats()
    _print_cache_stats(stats)


@cache_app.command("clear")
def cache_clear(
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Wipe all cached data (L1 + L2)."""
    if not confirm:
        typer.confirm("This will delete all cached LLM responses, locators, and plans. Continue?", abort=True)
    from oapw.cache.manager import get_cache
    get_cache().clear_all()
    console.print("[green]Cache cleared.[/]")


@cache_app.command("prune")
def cache_prune() -> None:
    """Remove expired entries from the SQLite cache."""
    from oapw.cache.manager import get_cache
    removed = get_cache().prune()
    console.print(f"[green]Pruned {removed} expired entries.[/]")


def _print_cache_stats(stats: dict) -> None:
    table = Table(title="Cache Statistics", box=box.ROUNDED)
    table.add_column("Layer")
    table.add_column("Hits", justify="right")
    table.add_column("Misses", justify="right")
    table.add_column("Size", justify="right")

    l1 = stats["l1"]
    table.add_row("L1 Memory (LRU)", str(l1["hits"]), str(l1["misses"]),
                  f"{l1['size']} / {l1['max_size']}")

    l2 = stats["l2"]
    table.add_row("L2 Disk (SQLite)", str(l2["hits"]), str(l2["misses"]),
                  f"{l2['rows']} rows")
    console.print(table)


# ── kb sub-commands ───────────────────────────────────────────────────────────

@kb_app.command("sync")
def kb_sync(
    jira: str | None = typer.Option(None, "--jira", help="JQL query, e.g. 'project = PROJ AND issuetype = Story'"),
    confluence: str | None = typer.Option(None, "--confluence", help="CQL query, e.g. 'label = qa AND space = ENG'"),
    repo: list[str] | None = typer.Option(None, "--repo", help="Git repo URL (repeatable). e.g. --repo https://bitbucket.org/ws/backend --repo https://bitbucket.org/ws/frontend"),
    all_repos: bool = typer.Option(False, "--all-repos", help="Sync all repos defined as BITBUCKET_REPO_1..N in .env"),
    component: str | None = typer.Option(None, "--component", help="Jira component name for Confluence weighting"),
    branch: str | None = typer.Option(None, "--branch", help="Git branch for --repo syncs (default: BITBUCKET_BRANCH from .env, else 'main')"),
    username: str | None = typer.Option(None, "--username", help="Bitbucket username (uses keyring credential)"),
    max_results: int = typer.Option(0, "--max", help="Max items per Jira/Confluence source (0 = no limit, fetch all)"),
) -> None:
    """Sync Jira tickets, Confluence pages, and/or code repos into the knowledge base."""
    import os

    # Collect repos from .env when --all-repos is passed
    all_repo_urls: list[str] = list(repo or [])
    if all_repos:
        i = 1
        while True:
            url = os.environ.get(f"BITBUCKET_REPO_{i}", "").strip()
            if not url:
                break
            all_repo_urls.append(url)
            i += 1
        if not all_repo_urls:
            console.print("[yellow]--all-repos: no BITBUCKET_REPO_1, BITBUCKET_REPO_2, ... found in .env[/]")
            raise typer.Exit(1)

    # Resolve branch: CLI flag > BITBUCKET_BRANCH env var > "main"
    resolved_branch = branch or os.environ.get("BITBUCKET_BRANCH", "main")

    # Resolve username: CLI flag > BITBUCKET_USERNAME env var
    resolved_username = username or os.environ.get("BITBUCKET_USERNAME", "")

    asyncio.run(_kb_sync(jira, confluence, all_repo_urls, component, resolved_branch, resolved_username, max_results))


async def _kb_sync(
    jira_jql: str | None,
    conf_cql: str | None,
    repos: list[str],
    component: str | None,
    branch: str,
    username: str | None,
    max_results: int,
) -> None:
    if not jira_jql and not conf_cql and not repos:
        console.print("[yellow]Provide at least --jira, --confluence, or --repo.[/]")
        raise typer.Exit(1)

    if jira_jql:
        try:
            from oapw.enterprise.jira_ingest import JiraIngestor
            cap_note = f" (cap: {max_results})" if max_results > 0 else " (all tickets)"
            console.print(f"[bold]Ingesting Jira:[/] {jira_jql}{cap_note}")

            _last_print = [0]

            def _progress(added: int, total: int) -> None:
                # Print every 100 tickets to avoid flooding the terminal
                if total - _last_print[0] >= 100:
                    console.print(f"  … {added}/{total} ingested so far")
                    _last_print[0] = total

            result = await JiraIngestor().ingest_query(
                jira_jql, max_results=max_results, progress_cb=_progress,
                reconcile=True, include_unstamped=True,
            )
            console.print(
                f"  [green]✓[/] {result.added}/{result.total} tickets ingested"
                + (f" ({result.errors} errors)" if result.errors else "")
                + (f"; removed {result.deleted} entries for deleted tickets" if result.deleted else "")
            )
        except Exception as exc:
            console.print(f"[red]Jira ingest failed:[/] {exc}")

    if conf_cql:
        try:
            from oapw.enterprise.confluence_ingest import ConfluenceIngestor
            console.print(f"[bold]Ingesting Confluence:[/] {conf_cql}")
            conf_result = await ConfluenceIngestor().ingest_query(
                conf_cql, max_results=max_results, component=component,
                reconcile=True, include_unstamped=True,
            )
            console.print(
                f"  [green]✓[/] {conf_result.added}/{conf_result.total} pages ingested"
                + (f" ({conf_result.errors} errors)" if conf_result.errors else "")
                + (f"; removed {conf_result.deleted} entries for deleted pages" if conf_result.deleted else "")
            )
        except Exception as exc:
            console.print(f"[red]Confluence ingest failed:[/] {exc}")

    if repos:
        try:
            from oapw.enterprise.code_ingest import CodeIngestor
            ingestor = CodeIngestor()
            for url in repos:
                ingestor.add_repo(url, branch=branch, username=username or "")
            console.print(f"[bold]Syncing {len(repos)} code repo(s):[/]")
            results = await ingestor.sync_all()
            for r in results:
                if r.errors and not r.files_indexed:
                    console.print(f"  [red]✗[/] {r.repo_name}: failed ({r.errors} errors)")
                else:
                    status = "[green]✓[/]" if not r.errors else "[yellow]⚠[/]"
                    console.print(
                        f"  {status} {r.repo_name}: "
                        f"{r.files_indexed} files, {r.chunks_added} chunks"
                        + (f", sha {r.sha[:8]}" if r.sha else "")
                        + (f" ({r.errors} errors)" if r.errors else "")
                    )
        except Exception as exc:
            console.print(f"[red]Code ingest failed:[/] {exc}")


@kb_app.command("stats")
def kb_stats() -> None:
    """Show knowledge base document counts."""
    try:
        from collections import defaultdict

        from oapw.knowledge.vector_store import get_knowledge_store

        store = get_knowledge_store()
        col = store._get_collection()
        total = col.count()

        if total == 0:
            console.print("[yellow]Knowledge base is empty.[/]")
            return

        # Fetch all metadata (no embeddings/documents — fast)
        all_meta = col.get(include=["metadatas"])["metadatas"]

        # Aggregate
        jira_projects: dict[str, int] = defaultdict(int)       # project key → chunk count
        repo_files: dict[str, set] = defaultdict(set)          # repo → unique file paths
        repo_chunks: dict[str, int] = defaultdict(int)         # repo → chunk count

        for m in all_meta:
            source = m.get("source", "unknown")
            if source == "jira":
                key = m.get("jira_key", "UNKNOWN")
                project = key.split("-")[0] if "-" in key else key
                jira_projects[project] += 1
            elif source == "code":
                repo = m.get("repo_name", "unknown")
                repo_chunks[repo] += 1
                fp = m.get("file_path", "")
                if fp:
                    repo_files[repo].add(fp)

        # ── Jira table ────────────────────────────────────────────────────────
        console.print()
        jira_table = Table(
            title="📋  Jira Knowledge Base",
            box=box.ROUNDED,
            show_footer=True,
            header_style="bold cyan",
        )
        jira_table.add_column("Project", style="bold white")
        jira_table.add_column("Chunks (tickets)", justify="right",
                               footer=f"[bold]{sum(jira_projects.values()):,}[/]")

        for proj in sorted(jira_projects):
            jira_table.add_row(proj, f"{jira_projects[proj]:,}")

        console.print(jira_table)

        # ── Code repos table ──────────────────────────────────────────────────
        if repo_chunks:
            console.print()
            code_table = Table(
                title="💻  Code Repository Knowledge Base",
                box=box.ROUNDED,
                show_footer=True,
                header_style="bold cyan",
            )
            code_table.add_column("Repository", style="bold white")
            code_table.add_column("Files indexed", justify="right",
                                   footer=f"[bold]{sum(len(v) for v in repo_files.values()):,}[/]")
            code_table.add_column("Chunks", justify="right",
                                   footer=f"[bold]{sum(repo_chunks.values()):,}[/]")

            for repo in sorted(repo_chunks):
                code_table.add_row(
                    repo,
                    f"{len(repo_files.get(repo, set())):,}",
                    f"{repo_chunks[repo]:,}",
                )

            console.print(code_table)

        # ── Summary ───────────────────────────────────────────────────────────
        console.print()
        console.print(
            f"  Total: [bold green]{total:,}[/] documents  "
            f"([cyan]{sum(jira_projects.values()):,}[/] Jira  +  "
            f"[magenta]{sum(repo_chunks.values()):,}[/] code chunks)"
        )
        console.print()

    except RuntimeError as exc:
        console.print(f"[yellow]{exc}[/]")


@kb_app.command("clear")
def kb_clear(
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Remove all documents from the knowledge base."""
    if not confirm:
        typer.confirm("This will delete all indexed Jira/Confluence documents. Continue?", abort=True)
    try:
        from oapw.knowledge.vector_store import get_knowledge_store
        get_knowledge_store().clear()
        console.print("[green]Knowledge base cleared.[/]")
    except RuntimeError as exc:
        console.print(f"[yellow]{exc}[/]")


@kb_app.command("coverage")
def kb_coverage() -> None:
    """Show which Jira tickets have traced automated tests."""
    from oapw.core.config import get_config
    from oapw.enterprise.traceability import TraceabilityStore
    store = TraceabilityStore(db_path=get_config().traceability_db)
    summary = store.coverage_summary()
    table = Table(title="Test Coverage Summary", box=box.ROUNDED)
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Tests with traceability", str(summary["total_tests_traced"]))
    table.add_row("Jira tickets covered", str(summary["jira_tickets_covered"]))
    if summary["jira_keys"]:
        table.add_row("Ticket keys", ", ".join(summary["jira_keys"][:10]))
    console.print(table)


@kb_app.command("eval")
def kb_eval(
    label: str = typer.Option("run", "--label", help="Name for this run, e.g. baseline or chunking-500"),
    k: int = typer.Option(5, "--k", help="Cut-off: how many retrieved entries count"),
    mode: str = typer.Option("agents", "--mode", help="agents (their threshold) or ask (Ask the KB's threshold)"),
    settings: list[str] = typer.Option([], "--set", help="RAG setting for this run, e.g. --set rerank=false (repeatable)"),
    gate: list[str] = typer.Option([], "--min", help="Fail unless a metric reaches a value, e.g. --min recall=0.8"),
    file: Path | None = typer.Option(None, "--file", help="Questions file (default: the project's eval/questions.jsonl)"),
) -> None:
    """Measure retrieval against the project's evaluation set (hit rate, precision, recall, MRR, nDCG)."""
    from oapw import project as projects
    from oapw.knowledge import evaluate, rag_config
    from oapw.knowledge.embeddings import backend

    project = projects.current()
    if project is None:
        console.print("[red]No active project.[/]")
        raise typer.Exit(1)
    folder = evaluate.eval_dir(project)
    path = file or folder / "questions.jsonl"
    if not path.exists():
        console.print(f"[red]No questions at {path}[/]")
        raise typer.Exit(1)
    questions = evaluate.load(path)
    for item in settings:
        name, _, value = item.partition("=")
        rag_config.override(**{name.strip(): value.strip()})
    if mode not in ("agents", "ask"):
        console.print("[red]--mode is agents or ask[/]")
        raise typer.Exit(2)
    result = asyncio.run(evaluate.run(questions, evaluate.default_retriever(mode=mode), k=k))
    config = {"k": k, "mode": mode, "rag": rag_config.as_dict(), "questions": str(path), "embeddings": backend()}
    saved = evaluate.save(result, folder, label, config)
    table = Table(title=f"Retrieval @{k}: {label}", box=box.SIMPLE)
    for col in ("group", "n", *evaluate.METRICS, "refusal"):
        table.add_column(col, justify="right" if col != "group" else "left")
    for group, m in result["summary"].items():
        table.add_row(group, str(m.get("n", "")), *[f"{m[x]:.2f}" if x in m else "" for x in (*evaluate.METRICS, "refusal")])
    console.print(table)
    console.print(f"Saved {saved}")
    failed = []
    for item in gate:
        name, _, value = item.partition("=")
        got = result["summary"].get("all", {}).get(name.strip(), result["summary"].get("out-of-scope", {}).get(name.strip()))
        if got is None or got < float(value):
            failed.append(f"{name.strip()} {got if got is None else round(got, 3)} < {value}")
    if failed:
        console.print("[red]Below the minimum: " + "; ".join(failed) + "[/]")
        raise typer.Exit(2)


@kb_app.command("refresh-index")
def kb_refresh_index(
    keyword_only: bool = typer.Option(False, "--keyword-only", help="Rebuild only the keyword index"),
) -> None:
    """Rebuild the search indexes from the stored vectors and text (no re-embedding, no tokens)."""
    from oapw.knowledge.keyword import get_index
    from oapw.knowledge.vector_store import (
        VOYAGE_COLLECTIONS,
        get_knowledge_store,
        refresh_collection,
    )

    store = get_knowledge_store()
    client = store._get_client()
    for name in VOYAGE_COLLECTIONS.values():
        if not keyword_only:
            n = refresh_collection(client, name, log=console.print)
            console.print(f"[green]✓[/] {name}: search index rebuilt ({n} entries)")
        rows = get_index().build(name, client.get_collection(name))
        console.print(f"[green]✓[/] {name}: keyword index rebuilt ({rows} entries)")
    console.print("Restart the web app so it opens the rebuilt collections.")


@kb_app.command("eval-compare")
def kb_eval_compare(
    baseline: Path = typer.Argument(..., help="Results file of the baseline run"),
    new: Path = typer.Argument(..., help="Results file of the run to compare"),
) -> None:
    """Baseline against a later run, per metric, with the change."""
    import json

    from oapw.knowledge import evaluate

    rows = evaluate.compare(json.loads(baseline.read_text()), json.loads(new.read_text()))
    table = Table(title=f"{baseline.stem} → {new.stem}", box=box.SIMPLE)
    for col in ("group", "metric", "baseline", "new", "change"):
        table.add_column(col, justify="left" if col in ("group", "metric") else "right")
    for group, metric, a, b, d in rows:
        colour = "green" if d > 0.005 else "red" if d < -0.005 else "white"
        table.add_row(group, metric, f"{a:.2f}", f"{b:.2f}", f"[{colour}]{d:+.2f}[/]")
    console.print(table)


# ── auth sub-commands ─────────────────────────────────────────────────────────

@auth_app.command("bitbucket")
def auth_bitbucket(
    username: str = typer.Option(..., "--username", "-u", help="Bitbucket username"),
    token: str | None = typer.Option(None, "--token", "-t", help="API token (prompted if omitted). Create at: Bitbucket → Personal Settings → API tokens"),
) -> None:
    """Store your Bitbucket API token in the OS keyring.

    Bitbucket Cloud has replaced App Passwords with API tokens (required from July 2026).
    Create a token at: https://bitbucket.org/account/settings/api-tokens/
    Required scope: Repositories → Read
    """
    if not token:
        console.print(
            "[dim]Create your token at:[/] "
            "[link=https://bitbucket.org/account/settings/api-tokens/]"
            "https://bitbucket.org/account/settings/api-tokens/[/link]"
            "  [dim](scope: Repositories → Read)[/]"
        )
        token = typer.prompt("Bitbucket API token", hide_input=True)
    from oapw.enterprise.connectors.bitbucket import save_credential
    save_credential(username, token)
    console.print(f"[green]✓[/] API token saved for {username}. Use --username {username} with qa-team kb sync --repo.")


@auth_app.command("atlassian")
def auth_atlassian(
    email: str = typer.Option(..., "--email", "-e", help="Atlassian account email"),
    token: str | None = typer.Option(None, "--token", "-t", help="API token (prompted if omitted)"),
) -> None:
    """Store your Atlassian API token in the OS keyring."""
    if not token:
        token = typer.prompt("Atlassian API token", hide_input=True)
    from oapw.enterprise.atlassian_client import AtlassianClient
    AtlassianClient.save_token(email, token)
    console.print(f"[green]✓[/] Token saved for {email}. Set OAPW_ATLASSIAN_EMAIL={email} in your env.")


# ── generate sub-commands ─────────────────────────────────────────────────────

@generate_app.command("from-jira")
def generate_from_jira(
    ticket: str = typer.Argument(..., help="Jira ticket key, e.g. AUTH-42"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Output directory for the generated test file"),
    model: str | None = typer.Option(None, "--model", "-m", help="Override Ollama model"),
    no_kb: bool = typer.Option(False, "--no-kb", help="Skip knowledge base context retrieval"),
    mutate: int = typer.Option(0, "--mutate", help="Also generate N edge-case mutations (0 = disabled)"),
) -> None:
    """Generate a pytest test file from a Jira ticket."""
    asyncio.run(_generate_from_jira(ticket, out, model, not no_kb, mutate))


async def _generate_from_jira(
    ticket_key: str,
    out_dir: Path | None,
    model: str | None,
    use_kb: bool,
    mutate: int,
) -> None:
    from oapw.generators.from_jira import JiraTestGenerator
    gen = JiraTestGenerator(model=model, use_kb=use_kb)
    console.print(f"[bold]Generating test for[/] {ticket_key}…")
    result = await gen.generate(ticket_key, out_dir=out_dir)
    if not result.ok:
        console.print(f"[red]Error:[/] {result.error}")
        raise typer.Exit(1)
    if result.written:
        console.print(f"[green]✓[/] Written: {result.path}")
    else:
        console.print(result.test.code)

    if mutate > 0 and result.test.code:
        from oapw.generators.mutator import EdgeCaseMutator
        console.print(f"[bold]Generating {mutate} edge-case mutation(s)…[/]")
        mutator = EdgeCaseMutator(model=model)
        mutations = await mutator.mutate(result.test, count=mutate)
        if out_dir:
            paths = mutator.write_mutations(mutations, out_dir=out_dir)
            for p in paths:
                console.print(f"  [green]✓[/] {p}")
        else:
            for m in mutations:
                console.print(f"\n[bold]# Mutation: {m.mutation_type}[/] — {m.description}")
                console.print(m.code)


@generate_app.command("from-story")
def generate_from_story(
    story: str = typer.Argument(..., help="User story text, e.g. 'As a user I want to reset my password'"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Output directory"),
    feature: str | None = typer.Option(None, "--feature", "-f", help="Short feature name for the filename"),
    model: str | None = typer.Option(None, "--model", "-m", help="Override Ollama model"),
    no_kb: bool = typer.Option(False, "--no-kb", help="Skip knowledge base context retrieval"),
) -> None:
    """Generate a pytest test file from a plain-text user story."""
    asyncio.run(_generate_from_story(story, out, feature or "", model, not no_kb))


async def _generate_from_story(
    story: str,
    out_dir: Path | None,
    feature_name: str,
    model: str | None,
    use_kb: bool,
) -> None:
    from oapw.generators.from_user_story import UserStoryGenerator
    gen = UserStoryGenerator(model=model, use_kb=use_kb)
    console.print("[bold]Generating test from user story…[/]")
    result = await gen.generate(story, feature_name=feature_name, out_dir=out_dir)
    if not result.ok:
        console.print(f"[red]Error:[/] {result.error}")
        raise typer.Exit(1)
    if result.written:
        console.print(f"[green]✓[/] Written: {result.path}")
    else:
        console.print(result.test.code)


@generate_app.command("smoke")
def generate_smoke(
    url: str = typer.Argument(..., help="Base URL to crawl, e.g. http://localhost:3000"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Output directory"),
    max_pages: int = typer.Option(10, "--max-pages", help="Maximum pages to crawl"),
    model: str | None = typer.Option(None, "--model", "-m", help="Override Ollama model"),
) -> None:
    """Crawl a live URL and generate smoke tests for discovered pages."""
    asyncio.run(_generate_smoke(url, out, max_pages, model))


async def _generate_smoke(
    url: str,
    out_dir: Path | None,
    max_pages: int,
    model: str | None,
) -> None:
    from oapw.generators.crawler import SmokeTestCrawler
    crawler = SmokeTestCrawler(model=model)
    console.print(f"[bold]Crawling[/] {url} (max {max_pages} pages)…")
    results = await crawler.crawl_and_generate(url, max_pages=max_pages, out_dir=out_dir)
    for r in results:
        if r.written:
            console.print(f"[green]✓[/] {r.path}")
        elif r.error:
            console.print(f"[red]✗[/] {r.test.test_name}: {r.error}")
        else:
            console.print(f"\n[bold]{r.test.test_name}[/]")
            console.print(r.test.code)


# ── Environment URL resolver (service names and aliases live in oapw.team.envs) ─────────

def _resolve_env(env_name: str, service: str = "") -> tuple[str, str, dict[str, str]]:
    """Return (base_url, api_url, all_service_urls) for the given environment.

    Args:
        env_name: dev | qa | rc | stg (production is not a target)  (or aliases: release, staging, production)
        service:  which service to use as the primary base URL (default: the project's main web app)

    Returns a 3-tuple:
        base_url        → OAPW_APP_BASE_URL override
        api_url         → OAPW_APP_API_BASE_URL override
        all_urls        → dict of {service_name: url} for all services in this env
    """
    from oapw.team.envs import EnvError, load_env

    try:
        profile = load_env(env_name)  # refuses production (owner's decision, 15 Dec 2026)
    except EnvError as exc:
        raise typer.BadParameter(str(exc)) from exc

    base_url = profile.url(service) or profile.web_url
    return base_url, profile.api_url, dict(profile.services)


def _apply_env(env_name: str, service: str = "") -> tuple[str, dict[str, str]]:
    """Apply env URLs to os.environ and return (base_url, all_urls).

    Must be called before get_config() is invoked so config picks up the values.
    """
    import os
    base_url, api_url, all_urls = _resolve_env(env_name, service)
    os.environ["OAPW_APP_BASE_URL"] = base_url
    if api_url:
        os.environ["OAPW_APP_API_BASE_URL"] = api_url
    return base_url, all_urls


# ── oapw run ─────────────────────────────────────────────────────────────────

@run_app.command("goal")
def run_goal(
    goal: str = typer.Argument(..., help="Natural language goal to achieve in the browser"),
    url: str | None = typer.Option(None, "--url", "-u", help="Starting URL (full URL, or the name of one of the environment's services, e.g. web, admin)"),
    env: str | None = typer.Option(None, "--env", "-e", help="Target environment: dev | qa | rc | stg (production is not a target)"),
    model: str | None = typer.Option(None, "--model", "-m", help="Ollama model override"),
    mode: str = typer.Option("step", "--mode", help="Execution mode: 'step' (default, action-by-action) or 'script' (Webwright-style, generates reusable .py)"),
    max_steps: int = typer.Option(50, "--max-steps", help="Hard cap on total steps (step mode only)"),
    max_retries: int = typer.Option(2, "--max-retries", help="Retries per failed step (step mode only)"),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Enable human-in-loop console prompts (step mode only)"),
    headless: bool = typer.Option(True, "--headless/--no-headless", help="Run browser headlessly"),
    report: bool = typer.Option(False, "--report", help="Generate an HTML + JSON report in .oapw/reports/"),
    junit: bool = typer.Option(False, "--junit", help="Also write a JUnit XML file alongside the HTML report"),
    save_as: Path | None = typer.Option(None, "--save-as", help="Save the generated script to this path (script mode only)"),
    approve_script: bool = typer.Option(False, "--approve-script", help="Run the generated script without asking first (script mode only; it still runs sandboxed)"),
) -> None:
    """Run an AI agent to achieve a natural-language GOAL in a live browser.

    Step mode (default): action-by-action execution with self-healing locators.
    Script mode (--mode script): generates a reusable Playwright Python file.

    Example::

        oapw run goal "Navigate to the worker list" --env qa
        oapw run goal "Test the login flow" --env qa --mode script --report
        oapw run goal "Open the reports page" --env qa --url reports
    """
    import os
    resolved_url = url or ""
    resolved_env = env or ""

    if env:
        service = url if url and not url.startswith("http") else ""
        base_url, all_urls = _apply_env(env, service)
        if not resolved_url or not resolved_url.startswith("http"):
            resolved_url = base_url
        env_line = f"  [dim]env: {env}  ({', '.join(f'{k}={v}' for k, v in list(all_urls.items())[:3])} …)[/]"
        console.print(env_line)
    elif not resolved_url:
        resolved_url = os.environ.get("OAPW_APP_BASE_URL", "http://localhost:3000")

    # Issue #18: legacy run modes obey the same production refusal as team
    # runs — a --url pointing at a production host is refused in both step
    # and script mode, however the env was resolved.
    from urllib.parse import urlparse as _urlparse

    from oapw.team.envs import canonical_host, is_prod_host
    if resolved_url and is_prod_host(canonical_host(_urlparse(resolved_url).hostname)):
        console.print(f"[red]Refusing to run against production host "
                      f"{_urlparse(resolved_url).hostname}. Production is never tested.[/]")
        raise typer.Exit(2)

    if mode not in ("step", "script"):
        console.print(f"[red]Unknown --mode '{mode}'. Use 'step' or 'script'.[/]")
        raise typer.Exit(1)

    asyncio.run(
        _run_goal(
            goal=goal,
            url=resolved_url,
            env=resolved_env,
            model=model,
            mode=mode,
            max_steps=max_steps,
            max_retries=max_retries,
            interactive=interactive,
            headless=headless,
            report=report,
            junit=junit,
            save_as=save_as,
            approve_script=approve_script,
        )
    )


async def _run_goal(
    goal: str,
    url: str,
    env: str,
    model: str | None,
    mode: str,
    max_steps: int,
    max_retries: int,
    interactive: bool,
    headless: bool,
    report: bool,
    junit: bool,
    save_as: Path | None,
    approve_script: bool = False,
) -> None:

    console.print(f"[bold]Goal:[/] {goal}")
    console.print(f"[bold]URL :[/] {url}  [dim][mode: {mode}][/]\n")

    import time as _time
    wall_start = _time.monotonic()

    if mode == "script":
        await _run_goal_script(goal, url, env, model, headless, report, junit, save_as, wall_start, approve_script)
    else:
        await _run_goal_step(goal, url, env, model, max_steps, max_retries,
                             interactive, headless, report, junit, wall_start)


async def _run_goal_step(
    goal: str,
    url: str,
    env: str,
    model: str | None,
    max_steps: int,
    max_retries: int,
    interactive: bool,
    headless: bool,
    report: bool,
    junit: bool,
    wall_start: float,
) -> None:
    import time as _time

    from oapw.agents.hooks import ConsoleHook, HookEvent, HookRegistry
    from oapw.agents.runner import AgentRunner
    from oapw.core.browser import managed_browser

    hooks = HookRegistry()
    if interactive:
        hook = ConsoleHook()
        hooks.register(HookEvent.STEP_FAILED, hook)
        hooks.register(HookEvent.LOOP_DETECTED, hook)
        hooks.register(HookEvent.PLAN_READY, hook)

    runner = AgentRunner(model=model, hooks=hooks, max_steps=max_steps, max_retries=max_retries)

    async with managed_browser(headless=headless) as mgr:
        async with mgr.new_page() as page:
            await page.goto(url)
            result = await runner.run(goal, page)

    status_color = "green" if result.ok else "red"
    console.print(
        f"\n[{status_color}][bold]Status:[/bold] {result.status.value}[/]"
        f"  ({result.duration_ms:.0f} ms)"
    )
    console.print(f"Steps executed: {len(result.steps_executed)}")
    if result.failed_steps:
        console.print(f"[red]Failed steps:[/] {len(result.failed_steps)}")
        for s in result.failed_steps:
            console.print(f"  • {s.step.description}: {s.error}")
    if result.error:
        console.print(f"[red]Error:[/] {result.error}")

    if report:
        from oapw.reporting.builder import ReportBuilder, RunReport, StepReport
        step_reports = [
            StepReport(
                action=r.step.action.value,
                description=r.step.description or "",
                passed=r.success,
                duration_ms=r.duration_ms,
                error=r.error or "",
                screenshot=str(getattr(r, "screenshot", "") or ""),
                kb_context_used=False,
            )
            for r in result.steps_executed
        ]
        run_report = RunReport(
            goal=goal, env=env, url=url, mode="step",
            status="passed" if result.ok else "failed",
            duration_seconds=(_time.monotonic() - wall_start),
            steps=step_reports,
            assertions_passed=sum(1 for r in result.steps_executed if r.success and r.step.action.value == "assert"),
            assertions_failed=sum(1 for r in result.steps_executed if not r.success and r.step.action.value == "assert"),
        )
        report_dir = ReportBuilder().build(run_report, junit=junit)
        console.print(f"\n[bold]Report:[/] {report_dir}")
        console.print(f"  HTML: {report_dir / 'report.html'}")
        if junit:
            console.print(f"  JUnit: {report_dir / 'junit.xml'}")

    if not result.ok:
        raise typer.Exit(1)


async def _run_goal_script(
    goal: str,
    url: str,
    env: str,
    model: str | None,
    headless: bool,
    report: bool,
    junit: bool,
    save_as: Path | None,
    wall_start: float,
    approve_script: bool = False,
) -> None:
    import time as _time

    from oapw.agents.script_executor import ScriptExecutor
    from oapw.agents.script_planner import ScriptPlanner
    from oapw.core.browser import managed_browser

    def _get_rag_safe():
        try:
            from oapw.knowledge.rag import get_rag_retriever
            return get_rag_retriever()
        except Exception:
            return None

    rag = _get_rag_safe()
    planner = ScriptPlanner(model=model, rag=rag)
    executor = ScriptExecutor(planner=planner)

    console.print("[dim]Generating Playwright script…[/]")
    async with managed_browser(headless=headless) as mgr:
        async with mgr.new_page() as page:
            await page.goto(url)
            script = await planner.plan(goal, page)

    console.print(f"[dim]Script generated ({len(script.splitlines())} lines).[/]")

    def approver(digest: str, code: str) -> bool:
        if approve_script:
            return True
        console.print(f"\n[bold]Generated script[/] ({len(code.splitlines())} lines, hash {digest[:12]}):")
        console.print("\n".join(code.splitlines()[:40]))
        return typer.confirm("Run this generated script in the sandbox?", default=False)

    from urllib.parse import urlparse
    host = urlparse(url).hostname
    result = await executor.execute(script, goal=goal, save_as=save_as, approver=approver,
                                    allowed_hosts={host} if host else None)

    status_color = "green" if result.passed else "red"
    console.print(
        f"\n[{status_color}][bold]{'PASSED' if result.passed else 'FAILED'}[/bold][/]"
        f"  (iterations: {result.iterations}, "
        f"assertions: {result.assertions_passed} passed / {result.assertions_failed} failed)"
    )
    console.print(f"[bold]Script:[/] {result.script_path}")
    if result.output:
        console.print("\n[dim]--- Output ---[/]")
        console.print(result.output[-2000:])
    if result.error and not result.passed:
        console.print("\n[red]--- Error ---[/]")
        console.print(result.error[-1000:])

    if report:
        from oapw.reporting.builder import ReportBuilder, RunReport
        run_report = RunReport(
            goal=goal, env=env, url=url, mode="script",
            status="passed" if result.passed else "failed",
            duration_seconds=(_time.monotonic() - wall_start),
            script_path=str(result.script_path),
            assertions_passed=result.assertions_passed,
            assertions_failed=result.assertions_failed,
        )
        report_dir = ReportBuilder().build(run_report, junit=junit)
        console.print(f"\n[bold]Report:[/] {report_dir}")

    if not result.passed:
        raise typer.Exit(1)


# ── oapw qa ──────────────────────────────────────────────────────────────────

@app.command("qa")
def qa_run(
    goal: str = typer.Argument(..., help="Natural language QA goal"),
    env: str | None = typer.Option(None, "--env", "-e", help="Target environment: dev | qa | rc | stg (production is not a target)"),
    service: str | None = typer.Option(None, "--service", "-s", help="Service to test: the name of one of the environment's services (default: the main web app)"),
    model: str | None = typer.Option(None, "--model", "-m", help="Ollama model override"),
    top_k: int = typer.Option(20, "--top-k", help="Max tests to select"),
    no_investigate: bool = typer.Option(False, "--no-investigate", help="Skip investigation step"),
    no_report: bool = typer.Option(False, "--no-report", help="Suppress console report"),
) -> None:
    """Run the QA Agent for a natural-language GOAL.

    The agent parses your goal, selects relevant tests, executes them,
    judges failures with LLM assistance, and optionally drafts JIRA bugs.

    Example::

        oapw qa "regression of the login flow" --env qa
        oapw qa "smoke test the reports page" --env qa --service reports
        oapw qa "smoke test checkout on staging" --env stg --top-k 5
    """
    if env:
        base_url, all_urls = _apply_env(env, service or "")
        svc = service or "web"
        console.print(f"  [bold]Environment:[/] {env.upper()}  →  {base_url}")
        if len(all_urls) > 1:
            console.print(
                "  [dim]Other services: "
                + "  ".join(f"{k}={v}" for k, v in list(all_urls.items()) if k != (svc + "_web").replace("-", "_"))[:120]
                + "[/]"
            )

    asyncio.run(
        _qa_run(
            goal=goal,
            model=model,
            top_k=top_k,
            investigate=not no_investigate,
            print_report=not no_report,
        )
    )


async def _qa_run(
    goal: str,
    model: str | None,
    top_k: int,
    investigate: bool,
    print_report: bool,
) -> None:
    from oapw.qa_agent.orchestrator import QaOrchestrator

    orchestrator = QaOrchestrator(
        model=model,
        top_k=top_k,
        investigate_bugs=investigate,
        print_report=print_report,
    )
    result = await orchestrator.run(goal)
    if result.failed > 0:
        raise typer.Exit(1)


# ── oapw init ─────────────────────────────────────────────────────────────────

@app.command("init")
def init_project(
    target: Path = typer.Argument(Path("."), help="Directory to initialise (default: current)"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite existing files"),
) -> None:
    """Bootstrap an oapw project in TARGET directory.

    Creates:
      - conftest.py          — pytest fixtures
      - .env.example         — environment variable template
      - tests/__init__.py    — test package
      - tests/test_example.py — starter test

    Example::

        oapw init my-qa-project
        cd my-qa-project
        cp .env.example .env && editor .env
        poetry run pytest tests/
    """
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=True)

    files: dict[str, str] = {
        "conftest.py": _INIT_CONFTEST,
        ".env.example": _INIT_ENV_EXAMPLE,
        "tests/__init__.py": "",
        "tests/test_example.py": _INIT_TEST_EXAMPLE,
    }

    written: list[str] = []
    skipped: list[str] = []

    for rel_path, content in files.items():
        dest = target / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and not force:
            skipped.append(rel_path)
            continue
        dest.write_text(content, encoding="utf-8")
        written.append(rel_path)

    console.print(f"\n[bold]Initialised a test project in[/] {target}\n")
    for f in written:
        console.print(f"  [green]created[/] {f}")
    for f in skipped:
        console.print(f"  [yellow]skipped[/] {f} (already exists — use --force to overwrite)")

    console.print(
        "\n[dim]Next steps:[/]\n"
        f"  cd {target}\n"
        "  cp .env.example .env\n"
        "  # Edit .env with your app URL and Ollama settings\n"
        "  poetry run pytest tests/\n"
    )


_INIT_CONFTEST = '''"""Project conftest — QA Agent Team fixtures are available automatically via the plugin."""

from __future__ import annotations
import os
import pytest


@pytest.fixture(scope="session")
def base_url() -> str:
    return os.getenv("OAPW_APP_BASE_URL", "http://localhost:3000")
'''

_INIT_ENV_EXAMPLE = """# oapw environment configuration — copy to .env and fill in your values
OAPW_APP_BASE_URL=http://localhost:3000
OAPW_APP_API_BASE_URL=http://localhost:3000/api

OAPW_OLLAMA_BASE_URL=http://localhost:11434
OAPW_OLLAMA_DEFAULT_MODEL=qwen2.5:3b
OAPW_EMBED_MODEL=nomic-embed-text

# Optional: Atlassian integration
# OAPW_ATLASSIAN_URL=https://company.atlassian.net
# OAPW_ATLASSIAN_EMAIL=you@company.com
# OAPW_ATLASSIAN_API_TOKEN=your_token_here

# Optional: browser settings
OAPW_BROWSER_HEADLESS=true
OAPW_BROWSER_SLOW_MO=0
"""

_INIT_TEST_EXAMPLE = '''"""Starter test — replace with your own scenarios."""

from __future__ import annotations
import pytest

pytestmark = pytest.mark.asyncio


async def test_home_page_loads(oapw_page, base_url):
    """Smoke test: home page loads without errors."""
    await oapw_page.goto(base_url)
    await oapw_page.ai_assert("The page loaded successfully and is visible")


async def test_home_page_accessibility(oapw_page, oapw_accessibility, base_url):
    """Accessibility: home page should have no critical WCAG violations."""
    await oapw_page.goto(base_url)
    report = await oapw_accessibility.check(oapw_page.page)
    report.assert_no_critical()


async def test_home_page_performance(oapw_page, oapw_performance, base_url):
    """Performance: TTFB < 2s, FCP < 3s."""
    await oapw_page.goto(base_url)
    metrics = await oapw_performance.capture(oapw_page.page)
    metrics.assert_ttfb_under(2000)
    metrics.assert_fcp_under(3000)
'''


# ── version ───────────────────────────────────────────────────────────────────

@app.command()
def version() -> None:
    """Print the QA Agent Team version."""
    console.print(f"QA Agent Team [bold]{__version__}[/]")


if __name__ == "__main__":
    app()
