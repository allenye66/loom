"""`loom` CLI — thin wrapper over the same core the dashboard uses."""

from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import webbrowser

import typer
from rich.console import Console
from rich.table import Table

from loom import harness
from loom.core import claude_session
from loom.core import doctor as doctor_mod
from loom.core import categories, manager, overlay, registry, repos, setuprun
from loom.core import worktree as wt
from loom.core.config import LOOM_API_HOST, LOOM_API_PORT, load_repo_config
from loom.core.tests import build_test_run, serialize_lock

app = typer.Typer(no_args_is_help=True, add_completion=False, help="parallel git-worktree dev orchestrator")
console = Console()

# The agent-facing harness (loom/harness.py): see + drive loom's chats from any shell — every
# loom chat's agent is told about these in its system prompt.
app.add_typer(harness.chats_app, name="chats")
app.add_typer(harness.categories_app, name="categories")
app.add_typer(harness.board_app, name="board")
app.add_typer(harness.notes_app, name="notes")
app.add_typer(harness.qa_app, name="qa")
app.command("whoami")(harness.whoami)
app.command("projects")(harness.projects)
app.command("notify")(harness.notify)
app.command("lead")(harness.lead_cmd)
app.command("report")(harness.report_cmd)
app.command("team")(harness.team_cmd)
app.command("find-pr")(harness.find_pr)
app.command("find")(harness.find_pr)  # same thing — it finds sessions as well as PRs
app.add_typer(harness.index_app, name="index")
app.add_typer(harness.artifact_app, name="artifact")
app.add_typer(harness.pr_app, name="pr")
app.command("setup")(harness.setup_cmd)


@app.command("overlay-export")
def overlay_export(path: str = typer.Argument("chats.json", help="where to write the pre-D51 style chats.json")) -> None:
    """Write every chat's overlay (name, star, archive, tags, team …) out as a chats.json — the way back to an older loom, or just a readable dump. Stop `loom serve` first if you will run an older loom on it."""
    n = overlay.export_json(path)
    console.print(f"wrote {n} chats to {path}")


@app.command("registry-export")
def registry_export(path: str = typer.Argument("registry.json", help="where to write the pre-D53 style registry.json")) -> None:
    """Write every task (worktree, branch, ports, state …) out as a registry.json — the way back to an older loom, or just a readable dump. Stop `loom serve` first if you will run an older loom on it."""
    n = registry.export_json(path)
    console.print(f"wrote {n} tasks to {path}")


@app.command("categories-export")
def categories_export(path: str = typer.Argument("categories.json", help="where to write the pre-D54 style categories.json")) -> None:
    """Write the sidebar categories and which chat is filed where as a categories.json — the way back to an older loom, or a readable dump."""
    n = categories.export_json(path)
    console.print(f"wrote {n} categories to {path}")


@app.command("repos-export")
def repos_export(path: str = typer.Argument("repos.json", help="where to write the pre-D54 style repos.json")) -> None:
    """Write the registered projects as a repos.json — the way back to an older loom, or a readable dump."""
    n = repos.export_json(path)
    console.print(f"wrote {n} projects to {path}")


@app.command()
def doctor() -> None:
    """Preflight: check loom's prerequisites (git/uv/node/claude, optional bun/tmux/gh/docker)."""
    checks = doctor_mod.run_checks()
    table = Table("check", "status", "hint")
    for c in checks:
        table.add_row(c["name"], "[green]ok[/]" if c["ok"] else "[red]MISSING[/]", c["hint"])
    console.print(table)
    raise typer.Exit(0 if doctor_mod.all_ok(checks) else 1)


@app.command()
def serve(
    host: str = LOOM_API_HOST,
    port: int = LOOM_API_PORT,
    reload: bool = False,
    open_browser: bool = True,
) -> None:
    """Run the dashboard + API."""
    import uvicorn

    url = f"http://{host}:{port}"
    # Chats this server launches inherit it, so their `loom` CLI talks to THIS server.
    os.environ["LOOM_API_URL"] = url
    os.environ["LOOM_BIND_HOST"] = host  # the server's Host/Origin guard is only on when loom listens on loopback
    console.print(f"[bold magenta]loom[/] → {url}")
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(url)
    uvicorn.run("loom.server.app:app", host=host, port=port, reload=reload)


@app.command("repo-add")
def repo_add(root: str) -> None:
    """Register a repo as a project (any git repo; a .loom.yaml is optional)."""
    info = repos.register(root)
    console.print(f"registered [bold]{info['name']}[/] → {info['root']}")


@app.command("repo-hide")
def repo_hide(name: str) -> None:
    """Hide a project from the dashboard (its chats keep running; nothing is deleted)."""
    try:
        repos.set_hidden(name, True)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    console.print(f"hid [bold]{name}[/] — `loom repo-unhide {name}` (or re-add it) to bring it back")


@app.command("repo-unhide")
def repo_unhide(name: str) -> None:
    """Show a hidden project in the dashboard again."""
    try:
        repos.set_hidden(name, False)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    console.print(f"showing [bold]{name}[/] again")


def _echo_new(path: str, pos: int) -> int:
    """Print what was appended to a log since byte `pos` (dim); returns the new position. A shrunk file = a fresh run began: start over."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return pos
    if size < pos:
        pos = 0
    if size > pos:
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read()
        console.print(data.decode("utf-8", "replace"), end="", style="dim", markup=False, highlight=False)
        pos += len(data)
    return pos


@app.command()
def new(
    branch: str,
    repo: str = typer.Option(".", "--repo", "-r", help="path to the target repo"),
    base: str | None = typer.Option(None, "--base", help="base branch (default: .loom.yaml, else git's default branch)"),
    agent: str = typer.Option("claude", "--agent", "-a", help="agent CLI for the task chat: claude | grok | codex"),
) -> None:
    """Create a worktree + isolated env for a branch. Blocks until the repo's `setup:` is done (there's no server here to carry on in), printing its output."""
    cfg = load_repo_config(repo)
    log = setuprun.log_path(wt.slugify(branch.strip()))
    pos = os.path.getsize(log) if os.path.exists(log) else 0
    box: dict = {}

    def work() -> None:
        try:
            box["task"] = manager.create_task(cfg, branch, base, agent=agent, block_setup=True)
        except BaseException as e:  # noqa: BLE001 — re-raised below, on the main thread
            box["err"] = e

    th = threading.Thread(target=work, daemon=True)
    th.start()
    while th.is_alive():  # stream the setup log while it runs
        pos = _echo_new(log, pos)
        th.join(0.3)
    _echo_new(log, pos)
    if "err" in box:
        raise box["err"]
    task = box["task"]
    if task.state.value == "error":
        console.print(f"[red]error:[/] {task.note}")
        raise typer.Exit(1)
    st = setuprun.status(task.id)
    if st and st["status"] != "done":
        console.print(f"[yellow]warning:[/] setup {setuprun.describe(st)} — log: {st.get('log_path')}   (`loom setup {task.id}` re-runs it)")
    console.print(f"[green]created[/] [bold]{task.id}[/] @ {task.worktree_path}")
    if task.ports:
        console.print(f"  backend :{task.ports.backend}   frontend :{task.ports.frontend}")
    console.print(f"  cd {task.worktree_path}")


@app.command("ls")
def ls() -> None:
    """List all tasks."""
    tasks = registry.list_tasks()
    if not tasks:
        console.print("no tasks yet — [dim]loom new <branch> -r <repo>[/]")
        return
    table = Table("task", "repo", "state", "backend", "frontend", "worktree")
    for t in tasks:
        table.add_row(
            t.id, t.repo, t.state.value,
            str(t.ports.backend) if t.ports else "-",
            str(t.ports.frontend) if t.ports else "-",
            t.worktree_path,
        )
    console.print(table)


@app.command()
def rm(task_id: str, force: bool = typer.Option(False, "--force", "-f")) -> None:
    """Remove a task and its worktree."""
    manager.remove_task(task_id, force=force)
    console.print(f"removed {task_id}")


@app.command()
def test(task_id: str, pytest_args: str = typer.Argument("")) -> None:
    """Run the isolated test suite for a task (foreground)."""
    task = registry.get_task(task_id)
    if not task:
        console.print("[red]unknown task[/]")
        raise typer.Exit(1)
    cfg = load_repo_config(task.repo_root)
    command, cwd, env = build_test_run(task, cfg, pytest_args)
    console.print(f"[dim]$ {command}[/]  (cwd={cwd})")
    ctx = serialize_lock() if cfg.test.isolation == "serialize" else contextlib.nullcontext()
    with ctx:
        rc = subprocess.run(command, shell=True, cwd=cwd, env={**os.environ, **env}).returncode
    raise typer.Exit(rc)


@app.command()
def start(task_id: str) -> None:
    """Start the task's dev services (Phase 2)."""
    task = registry.get_task(task_id)
    if not task:
        console.print("[red]unknown task[/]")
        raise typer.Exit(1)
    try:
        manager.start_task(load_repo_config(task.repo_root), task_id)
    except manager.ArchivedChat as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1) from e
    console.print(f"started services for {task_id}")


@app.command()
def stop(task_id: str) -> None:
    """Stop the task's dev services (keep the worktree)."""
    manager.stop_task(task_id)
    console.print(f"stopped {task_id}")


@app.command()
def claude(task_id: str, prompt: str = typer.Argument(None)) -> None:
    """Open a Claude Code session in the task's worktree (optionally seed a /skill)."""
    task = registry.get_task(task_id)
    if not task:
        console.print("[red]unknown task[/]")
        raise typer.Exit(1)
    console.print(claude_session.open_session(task.worktree_path, prompt))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
