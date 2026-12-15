"""`qa-team project …` and `qa-team serve` — projects (one per application under test) and the web app."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.console import Console
from rich.table import Table

from oapw import project as projects

project_app = typer.Typer(name="project", help="Projects: one per application under test", no_args_is_help=True)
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
    jql: Optional[list[str]] = typer.Option(None, "--jql", help="Jira query to import (repeatable)"),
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


def serve(
    port: int = typer.Option(7130, "--port"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in your browser"),
) -> None:
    """Start the QA team web app on http://127.0.0.1:PORT (this machine only)."""
    import threading
    import webbrowser

    import uvicorn

    from oapw.web.app import create_app

    url = f"http://127.0.0.1:{port}/"
    console.print(f"[bold]QA Agent Team[/] → {url}   (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(port), host="127.0.0.1", port=port, log_level="warning")
