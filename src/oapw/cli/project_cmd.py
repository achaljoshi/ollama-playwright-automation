"""`qa-team project …` and `qa-team serve` — projects (one per application under test) and the web app."""

from __future__ import annotations

from pathlib import Path

import typer
from rich import box
from rich.console import Console
from rich.table import Table

from oapw import project as projects

project_app = typer.Typer(name="project", help="Projects: one per application under test", no_args_is_help=True)
web_app = typer.Typer(name="web", help="Web app administration (hosted login)", no_args_is_help=True)


@web_app.command("reset-password")
def web_reset_password() -> None:
    """Clear the web login password and issue a fresh one-time setup code.

    The code is written to $OAPW_HOME/muse/setup-code.txt (0600); open the web
    app, enter that code on the setup page, and choose a new password. The
    code itself is never printed here. Restart the web app so it picks up
    setup mode.
    """
    from oapw.web import auth as web_auth

    try:
        web_auth.clear_password()
        path = web_auth.ensure_setup_code()
    except Exception as exc:
        console.print(f"[red]Could not reset the web password: {exc}[/]")
        raise typer.Exit(2) from exc
    console.print("[green]✓[/] Web password cleared. Restart the web app, open it, and enter the")
    console.print(f"one-time setup code from [bold]{path}[/] to choose a new password.")
console = Console()


@project_app.command("list")
def project_list() -> None:
    """All projects; the active one is marked."""
    active = projects.active_slug()
    table = Table(box=box.ROUNDED)
    for col in ("", "Id", "Name", "Test environments", "Data folder"):
        table.add_column(col)
    for p in projects.list_projects():
        table.add_row("●" if p.slug == active else "", p.slug, p.name,
                      ", ".join(e.name for e in p.test_environments) or "—", str(p.data_path))
    console.print(table)


@project_app.command("create")
def project_create(
    slug: str = typer.Argument(..., help="Id: lower-case letters, digits, dashes"),
    name: str = typer.Option(..., "--name", "-n"),
    description: str = typer.Option("", "--description", "-d"),
) -> None:
    """Create an empty project and make it active. Configure it in the web app (qa-team serve)."""
    try:
        p = projects.create(slug, name, description)
    except projects.ProjectError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc
    projects.set_active(p.slug)
    console.print(f"[green]✓[/] Created {p.slug}. Edit {p.folder / 'project.toml'} or run [bold]qa-team serve[/].")


@project_app.command("use")
def project_use(slug: str = typer.Argument(...)) -> None:
    """Make a project the active one (CLI and web app)."""
    try:
        projects.set_active(slug)
    except projects.ProjectError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc
    console.print(f"[green]✓[/] Active project: {slug}")


@project_app.command("import-env")
def project_import_env(
    slug: str = typer.Argument(...),
    name: str = typer.Option(..., "--name", "-n"),
    env_file: Path = typer.Option(Path(".env"), "--env-file"),
    data_dir: str = typer.Option("", "--data-dir", help="Reuse an existing data folder (keeps its knowledge base)"),
    production_hosts: str = typer.Option("", "--production-hosts", help="Comma-separated host suffixes"),
    jql: list[str] | None = typer.Option(None, "--jql", help="Jira query to import (repeatable)"),
) -> None:
    """Create a project from an existing oapw .env (OAPW_URL_{ENV}_{SERVICE}, BITBUCKET_REPO_N …)."""
    try:
        p = projects.import_from_dotenv(slug, name, env_file, data_dir=str(Path(data_dir).expanduser().resolve()) if data_dir else "",
                                        production_hosts=[h.strip() for h in production_hosts.split(",") if h.strip()],
                                        jira_jql=list(jql or []))
    except (projects.ProjectError, FileNotFoundError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc
    projects.set_active(p.slug)
    console.print(f"[green]✓[/] Imported {p.slug}: test environments "
                  f"{', '.join(e.name for e in p.test_environments)}; production (never tested): "
                  f"{', '.join(e.name for e in p.environments.values() if e.is_production) or '—'}")


def resolve_serve_options(host: str | None, extra_hosts: list[str] | None,
                          environ: dict[str, str] | None = None) -> tuple[str, tuple[str, ...]]:
    """Bind host + allowed extra Host headers for ``serve``.

    CLI options win; ``OAPW_WEB_HOST`` / ``OAPW_WEB_EXTRA_HOSTS`` (comma-separated)
    are the fallback for hosts that configure the app through the environment
    (e.g. Muse's tunnel setup). Defaults keep today's localhost-only behaviour.
    Extra hosts are exact Host header values (``qa.example.com`` or
    ``qa.example.com:8443``) the app's DNS-rebinding guard should accept.
    """
    import os
    env = os.environ if environ is None else environ
    bind = (host or env.get("OAPW_WEB_HOST", "")).strip() or "127.0.0.1"
    hosts = [h.strip() for h in (extra_hosts or []) if h.strip()]
    if not hosts:
        hosts = [h.strip() for h in env.get("OAPW_WEB_EXTRA_HOSTS", "").split(",") if h.strip()]
    return bind, tuple(dict.fromkeys(hosts))


def serve(
    port: int = typer.Option(7130, "--port"),
    host: str = typer.Option("", "--host", help="Bind address (default 127.0.0.1, or OAPW_WEB_HOST)"),
    extra_host: list[str] | None = typer.Option(
        None, "--extra-host",
        help="Extra Host header to accept, e.g. the tunnel hostname (repeatable; or OAPW_WEB_EXTRA_HOSTS)"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in your browser"),
) -> None:
    """Start the QA team web app on http://127.0.0.1:PORT (this machine only).

    Behind an outbound tunnel (Muse hosting): keep the bind on 127.0.0.1 and
    pass the tunnel hostname with --extra-host. The tunnel must authenticate
    users before the page loads — the app's per-run token is CSRF protection,
    not authentication. See docs/muse-integration.md.
    """
    import threading
    import webbrowser

    import uvicorn

    from oapw.web.app import create_app

    bind_host, extra_hosts = resolve_serve_options(host or None, extra_host)
    url = f"http://127.0.0.1:{port}/"
    console.print(f"[bold]QA Agent Team[/] → {url}   (Ctrl+C to stop)")
    if extra_hosts:
        console.print(f"[dim]Also accepting Host: {', '.join(extra_hosts)}[/]")
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(port, extra_hosts=extra_hosts), host=bind_host, port=port, log_level="warning")
