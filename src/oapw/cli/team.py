"""`qa-team team` — the QA Agent Team: tasks, board, dispatcher, STOP switch and the owner's cards."""

from __future__ import annotations

import asyncio
import json
from typing import Optional

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

team_app = typer.Typer(name="team", help="QA agent team: tasks, board, dispatcher and approvals", no_args_is_help=True)
console = Console()

_STAGE_STYLE = {
    "queued": "white", "running": "cyan", "gate": "cyan", "review": "magenta", "done": "green",
    "failed": "red", "blocked": "yellow", "needs_answer": "bold yellow",
}
_VERDICT_STYLE = {"passed": "green", "failed": "red", "unverified": "yellow", "": "dim"}


def _env_or_exit(env: str) -> str:
    from oapw.team.envs import EnvError, load_env
    try:
        return load_env(env).name
    except EnvError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc


@team_app.command("task")
def team_task(
    title: str = typer.Argument(..., help="What to test: free text, or a Jira key like ABC-123"),
    env: str = typer.Option(..., "--env", "-e", help="dev | qa | rc | stg (production is never a target)"),
    types: Optional[str] = typer.Option(
        None, "--types", "-t",
        help="Limit the testing types the orchestrator may use (e.g. functional,api). "
             "'smoke' alone runs only the environment health check.",
    ),
) -> None:
    """Create a QA task: the orchestrator checks it is ready, Smoke gates the env, cases are designed and run."""
    from oapw.team.service import create_task

    _env_or_exit(env)
    wanted = [t.strip() for t in (types or "").split(",") if t.strip()]
    try:
        task = create_task(title, env, wanted)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc
    console.print(f"[green]✓[/] Task [bold]{task.id}[/] on [bold]{task.env}[/]: {title}")
    console.print("  Next: [bold]qa-team team dispatch[/] to run it, [bold]qa-team team board[/] to watch it.")


@team_app.command("board")
def team_board(all_tasks: bool = typer.Option(False, "--all", help="Include finished tasks")) -> None:
    """Tasks and their work items by stage."""
    from oapw.team import approvals, board
    from oapw.team.store import stop_file

    if stop_file().exists():
        console.print(Panel(f"[bold red]STOP is set[/]: {stop_file().read_text(encoding='utf-8')}", box=box.ROUNDED))
    tasks = board.list_tasks()
    if not all_tasks:
        tasks = [t for t in tasks if t.status in ("open", "needs_answer")]
    if not tasks:
        console.print("[dim]No open tasks.[/] Create one with [bold]qa-team team task \"…\" --env qa[/].")
    for task in tasks:
        table = Table(title=f"{task.id} [{task.env}] {task.title} — {task.status}", box=box.ROUNDED,
                      title_justify="left", header_style="bold")
        table.add_column("Item")
        table.add_column("Agent")
        table.add_column("Stage")
        table.add_column("Verdict")
        table.add_column("Tries", justify="right")
        table.add_column("Note", overflow="fold", max_width=60)
        for item in board.list_items(task.id):
            table.add_row(
                item.id, item.agent_type,
                f"[{_STAGE_STYLE.get(item.stage, 'white')}]{item.stage}[/]",
                f"[{_VERDICT_STYLE.get(item.verdict, 'white')}]{item.verdict or '—'}[/]",
                str(item.attempts), item.reason or item.result.get("summary", ""),
            )
        console.print(table)
    open_cards = approvals.list_cards(status="open")
    if open_cards:
        console.print(f"\n[bold yellow]{len(open_cards)} card(s) waiting for you[/] — [bold]qa-team team cards[/]")


@team_app.command("show")
def team_show(task_id: str = typer.Argument(..., help="Task id, e.g. T3")) -> None:
    """A task's plan, items, evidence folders and event history."""
    from oapw.team import board

    task = board.get_task(task_id)
    if task is None:
        console.print(f"[red]No task {task_id}[/]")
        raise typer.Exit(1)
    console.print(Panel(f"[bold]{task.title}[/]\nenv: {task.env}   status: {task.status}   "
                        f"source: {task.source} {task.source_ref}", title=task.id, box=box.ROUNDED))
    if task.plan:
        console.print_json(json.dumps(task.plan))
    for item in board.list_items(task.id):
        console.print(f"[bold]{item.id}[/] {item.agent_type} — {item.stage} {item.verdict}")
        if item.evidence_dir:
            console.print(f"   evidence: {item.evidence_dir}")
        if item.reason:
            console.print(f"   {item.reason}")
    console.print("\n[bold]History[/]")
    for ev in board.events(task.id):
        console.print(f"  {ev['ts']}  {ev['item_id'] or '    '}  {ev['actor']:<13} {ev['kind']}  {ev['detail'][:90]}")


@team_app.command("dispatch")
def team_dispatch(
    loop: bool = typer.Option(False, "--loop", help="Keep dispatching until STOP is set"),
    interval: int = typer.Option(30, "--interval", help="Seconds between passes with --loop"),
    headless: bool = typer.Option(True, "--headless/--no-headless", help="Run browsers headlessly"),
) -> None:
    """Run the dispatcher: claims runnable work items and runs their agents."""
    from oapw.team import dispatcher

    def show(report: dispatcher.DispatchReport) -> None:
        for msg in report.messages:
            console.print(f"[yellow]{msg}[/]")
        for qid, outcome in report.applied:
            console.print(f"  applied {qid}: {outcome}")
        if report.resumed:
            console.print(f"  resumed after your answer: {', '.join(report.resumed)}")
        if report.ran:
            console.print(f"  ran: {', '.join(report.ran)}")
        if report.blocked:
            console.print(f"  [yellow]blocked:[/] {', '.join(report.blocked)}")
        if not (report.ran or report.blocked or report.resumed or report.applied or report.messages):
            console.print("  [dim]nothing to do[/]")

    try:
        if loop:
            asyncio.run(dispatcher.dispatch_loop(interval, headless=headless, on_pass=show))
        else:
            show(asyncio.run(dispatcher.dispatch_once(headless=headless)))
    except dispatcher.DispatcherBusy as exc:
        console.print(f"[yellow]{exc}[/]")
        raise typer.Exit(1) from exc


@team_app.command("stop")
def team_stop(reason: str = typer.Argument(..., help="Why everything is stopping")) -> None:
    """STOP switch: no new work starts and every write is refused until `qa-team team resume`."""
    from oapw.team import dispatcher
    dispatcher.stop(reason)
    console.print(f"[red]STOP set:[/] {reason}")


@team_app.command("resume")
def team_resume() -> None:
    """Lift the STOP switch."""
    from oapw.team import dispatcher
    dispatcher.resume()
    console.print("[green]Resumed.[/]")


@team_app.command("cards")
def team_cards(all_cards: bool = typer.Option(False, "--all", help="Include answered cards")) -> None:
    """Everything waiting for your decision."""
    from oapw.team import approvals

    cards = approvals.list_cards() if all_cards else approvals.list_cards(status="open")
    if not cards:
        console.print("[dim]Nothing is waiting for you.[/]")
        return
    for card in cards:
        opts = "\n".join(f"  {'→' if i == card.rec else ' '} {i}. {o}" for i, o in enumerate(card.options, 1))
        state = f"[bold yellow]{card.state}[/]" if card.status == "open" else f"{card.state}: {card.answer}. {card.answer_label}"
        console.print(Panel(
            f"{card.body}\n\n{opts}",
            title=f"{card.id} · {card.kind} · {card.agent} · {card.task_id or '-'} · {state}",
            subtitle=f"qa-team team answer {card.id} <option> [--note …]",
            box=box.ROUNDED, title_align="left",
        ))


@team_app.command("answer")
def team_answer(
    card_id: str = typer.Argument(..., help="Card id, e.g. Q4"),
    option: int = typer.Argument(..., help="Option number"),
    note: str = typer.Option("", "--note", "-n", help="Anything the agent should know"),
) -> None:
    """Answer a card. It is applied on the next dispatcher pass."""
    from oapw.team import approvals
    try:
        card = approvals.answer(card_id, option, note)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] {card.id}: {option}. {card.answer_label}")


@team_app.command("agents")
def team_agents() -> None:
    """Registered agents with their model, write permission and budget."""
    from oapw.team import agents as registry
    from oapw.team.config import agent_config, resolve_model, team_config

    registry.load_builtin()
    table = Table(title=f"QA agents (max parallel: {team_config().max_parallel})", box=box.ROUNDED)
    for col in ("Agent", "Model", "Writes", "Budget", "Tries", "Description"):
        table.add_column(col)
    for name in registry.names():
        cls = registry.get(name)
        cfg = agent_config(name)
        table.add_row(name, resolve_model(cfg.model), "yes" if cfg.writes else "no",
                      f"{cfg.budget_s}s", str(cfg.max_attempts), cls.description if cls else "")
    console.print(table)


@team_app.command("tick")
def team_tick(dispatch: bool = typer.Option(True, "--dispatch/--no-dispatch", help="Run the new work right away")) -> None:
    """Create due scheduled runs and auto-test watched stories (for launchd/cron when the web app is off)."""
    from oapw.team import dispatcher, schedules, stories

    async def _tick() -> list[str]:
        created = schedules.tick()
        try:
            created += await stories.watch_tick(lambda m: console.print(f"  {m}"))
        except Exception as exc:
            console.print(f"[yellow]story watcher: {exc}[/]")
        if created and dispatch:
            await dispatcher.dispatch_once()
        return created

    created = asyncio.run(_tick())
    console.print(f"created {', '.join(created)}" if created else "[dim]nothing due[/]")


@team_app.command("ledger")
def team_ledger(lines: int = typer.Option(20, "--lines", "-n")) -> None:
    """The last outward and blocked actions."""
    from oapw.team import ledger
    for line in ledger.tail(lines):
        console.print(line.replace("\t", "  "))
