"""High-level task lifecycle — the API the CLI and HTTP server both call."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from loom.core import agents
from loom.core import ports as ports_mod
from loom.core import process, registry, setuprun
from loom.core import sessions as sessions_mod
from loom.core import worktree as wt
from loom.core.config import DEFAULT_WORKTREE_BASE, LOGS_DIR, LOOM_HOME, RepoConfig, ensure_dirs
from loom.models import ServiceProc, Task, TaskState


def _ctx(cfg: RepoConfig, task: Task) -> dict:
    ctx: dict = {"worktree": task.worktree_path, "repo_root": cfg.root, "slug": task.id}
    if task.ports:
        ctx |= {
            "backend_port": task.ports.backend,
            "frontend_port": task.ports.frontend,
            # {offset} = this worktree's stable hash offset; a repo derives any other
            # per-worktree index (e.g. a DB number) from it in its .loom.yaml.
            "offset": task.ports.offset,
        }
    return ctx


def _render(s: str, ctx: dict) -> str:
    for k, v in ctx.items():
        s = s.replace("{" + k + "}", str(v))
    return s


# --- create / remove ----------------------------------------------------------
def create_task(
    cfg: RepoConfig,
    branch: str,
    base_branch: str | None = None,
    note: str | None = None,
    agent: str | None = None,
    block_setup: bool | None = None,
) -> Task:
    """Make the worktree and register the task. `setup:` runs in the background (core/setuprun.py): this waits ~10 s for it, so a fast setup is done
    by the time we return and a slow one no longer holds the chat hostage. `block_setup`: True = wait for all of it (the CLI, which has no server to
    carry on in), False = never wait, None = what the repo's `setup_blocking` says."""
    branch = (branch or "").strip()
    # Reject anything git can't use as a branch (spaces are the usual culprit) *before*
    # persisting, so a typo never leaves a broken task pointing at a worktree that the
    # `git worktree add` failed to create.
    if not branch or subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{branch}"], capture_output=True
    ).returncode != 0:
        raise ValueError(
            f"'{branch}' isn't a valid git branch name — no spaces or special characters "
            "(try e.g. 'booking-network-error')"
        )
    slug = wt.slugify(branch)
    if registry.get_task(slug):
        raise ValueError(f"Task '{slug}' already exists")
    if slug in _removing:
        raise ValueError(f"Task '{slug}' is still being removed — try again in a few seconds")
    base = base_branch or cfg.base_branch
    wt_base = Path(cfg.worktree_base).expanduser() if cfg.worktree_base else (DEFAULT_WORKTREE_BASE / cfg.name)
    wt_path = str(wt_base / slug)

    reclaim_archived_ports()
    taken = _taken_offsets()
    alloc = ports_mod.allocate(slug, cfg.ports.get("backend", 8000), cfg.ports.get("frontend", 3000), taken)

    chat_id = str(uuid.uuid4())  # the task's one chat, created with this id on first open
    locked_agent = agents.normalize_agent(agent)
    task = Task(
        id=slug, repo=cfg.name, repo_root=cfg.root, branch=branch, base_branch=base,
        worktree_path=wt_path, state=TaskState.created, ports=alloc,
        created_at=registry.now_iso(), updated_at=registry.now_iso(), note=note,
        chat_id=chat_id,
    )
    registry.upsert(task)
    # Lock agent + terminal mode before first open so resume launches the right CLI.
    sessions_mod.set_overlay(chat_id, {"agent": locked_agent, "mode": "terminal"})
    try:
        wt.add_worktree(cfg.root, branch, wt_path, base)
        task.state, task.note = TaskState.ready, None  # the worktree exists: the chat can open now, whatever setup is still doing
    except Exception as e:  # noqa: BLE001 — surface to the user via task.note
        task.state, task.note = TaskState.error, str(e)
        task.ports = None  # a worktree that never came up must not keep holding a port offset
    task = registry.upsert(task)
    if task.state == TaskState.ready:
        _start_setup(cfg, task, block_setup)
    return registry.get_task(task.id) or task


def _setup_commands(cfg: RepoConfig, task: Task) -> list[str]:
    ctx = _ctx(cfg, task)
    return [_render(c, ctx) for c in cfg.setup]


def _start_setup(cfg: RepoConfig, task: Task, block: bool | None = None) -> dict | None:
    """Kick off `setup:` for a task (see core/setuprun.py). Never raises: a setup that can't even start is a recorded failure, not a lost worktree."""
    cmds = _setup_commands(cfg, task)
    if not cmds:
        return None
    blocking = cfg.setup_blocking if block is None else block
    return setuprun.start(
        task.id, task.worktree_path, cmds, timeout_s=cfg.setup_timeout, wait=None if blocking else setuprun.GRACE_S,
    )


def rerun_setup(cfg: RepoConfig, task_id: str, *, block: bool = False) -> dict | None:
    """Run a task's `setup:` again (after a failure, a timeout, or a loom restart that interrupted it). Raises ValueError if the repo has none,
    setuprun.SetupRunning if it is running now."""
    task = registry.get_task(task_id)
    if not task:
        raise ValueError(f"unknown task '{task_id}'")
    if not cfg.setup:
        raise ValueError(f"{cfg.name} has no `setup:` in its .loom.yaml")
    return _start_setup(cfg, task, block)


def task_for_chat(chat_id: str) -> Task | None:
    """The task linked to a chat (strict 1:1 via chat_id), falling back to matching the
    chat's recorded cwd to a worktree for legacy tasks created before the link existed."""
    task = next((t for t in registry.list_tasks() if t.chat_id == chat_id), None)
    if task is None:
        cwd = next((s.get("cwd") for s in sessions_mod.build_index() if s["id"] == chat_id), None)
        if cwd:
            task = next((t for t in registry.list_tasks() if t.worktree_path == cwd), None)
    return task


def _taken_offsets() -> set[int]:
    """Port offsets currently in use — EXCLUDING error-state tasks. A task whose worktree failed to
    create (or was removed out-of-band) keeps a Ports in the registry but has no live worktree/stack,
    so counting its offset slowly starves the 1..PORT_RANGE pool. Error tasks get a fresh offset if
    ever (re)started (see reallocate_ports / start_task), so dropping them here is safe — a dead
    worktree's offset gets reused automatically."""
    return {t.ports.offset for t in registry.list_tasks() if t.ports and t.state != TaskState.error}


class ArchivedChat(RuntimeError):
    """Raised when something tries to start the dev stack of a task whose chat is archived. Archiving stops the stack and frees its ports (D47); a stack started
    anyway would be handed a fresh port offset that nothing would ever take back. The message is shown as-is."""


def chat_archived(task: Task) -> bool:
    return bool(task.chat_id and sessions_mod.overlay_all().get(task.chat_id, {}).get("archived"))


def _holds_dead_offset(task: Task, ov: dict) -> bool:
    """A task whose chat is archived and whose stack isn't up: its offset serves nothing."""
    return bool(
        task.ports and task.chat_id and ov.get(task.chat_id, {}).get("archived")
        and task.state != TaskState.running and not task.services
    )


def reclaim_archived_ports() -> list[str]:
    """Enforce "an archived chat holds no port offset" (D47). `release_ports` on archive is one background step, and it is not the only way an offset ends up
    on an archived chat's task: the step is lost if loom restarts (or the stop before it fails), a stack that kept running past the archive is stopped later
    by the reaper — which only stops it — and `start_task` hands a fresh offset to any task without one. 180 of the 300 offsets were held that way by chats
    archived weeks ago, and creating a chat failed with "no free port offset". So it is reconciled rather than hoped for: at startup, after each reaper pass,
    and before every allocation. A task whose stack is still up is left alone (the reaper stops it, and the next pass frees it). Returns the freed task ids."""
    ov = sessions_mod.overlay_all()
    ids = [t.id for t in registry.list_tasks() if _holds_dead_offset(t, ov)]
    if not ids:
        return []

    def free(task: Task) -> bool:
        if not _holds_dead_offset(task, ov):  # judged again on the current record — a concurrent unarchive/start keeps its offset
            return False
        task.ports = None
        return True

    registry.update_many(ids, free)
    return ids


def release_ports(task_id: str) -> Task | None:
    """Return a task's port offset to the pool (the pool is bounded — see ports.PORT_RANGE). Called when a chat is
    archived: an archived worktree's dev stack is already stopped, so it has no business holding
    an offset — otherwise dead tasks pile up and eventually starve `allocate()`. A fresh offset is
    handed out again on unarchive / next start (see `reallocate_ports`, `start_task`). Not the only line of defence:
    `reclaim_archived_ports` repairs whatever this misses."""
    task = registry.get_task(task_id)
    if not task or not task.ports:
        return task
    if task.services or task.state == TaskState.running:
        return task  # its stack is still up — the offset is in use. (Releasing it anyway is how archived chats came to be handed a fresh one later, D47.)
    task.ports = None
    task.updated_at = registry.now_iso()
    return registry.upsert(task)


def reallocate_ports(cfg: RepoConfig, task_id: str) -> Task | None:
    """Give a task a fresh port offset if it has none (unarchive path). Deterministic per branch,
    dodging offsets other live tasks currently hold — so an unarchived worktree may land on a
    different offset than it had before it was archived."""
    task = registry.get_task(task_id)
    if not task or task.ports:
        return task
    reclaim_archived_ports()
    taken = _taken_offsets()
    task.ports = ports_mod.allocate(task.id, cfg.ports.get("backend", 8000), cfg.ports.get("frontend", 3000), taken)
    task.updated_at = registry.now_iso()
    return registry.upsert(task)


def remove_task(task_id: str, force: bool = False) -> None:
    task = registry.get_task(task_id)
    if not task:
        return
    setuprun.forget(task_id)  # a running install must not keep writing into a worktree we're deleting
    stop_task(task_id)
    _remove_files(task, force)
    registry.delete(task_id)


def _remove_files(task: Task, force: bool) -> None:
    # Per-task scratch caches live under ~/.loom/cache/<task_id>/ (a repo's .loom.yaml points
    # tools there via {slug}, e.g. the per-worktree vite dep cache) — they die with the task,
    # so caches can't outlive their worktrees and quietly pile up.
    shutil.rmtree(LOOM_HOME / "cache" / task.id, ignore_errors=True)
    try:
        wt.remove_worktree(task.repo_root, task.worktree_path, force=force)
    except Exception:
        if not force:
            raise


# A forced removal is slow on a big worktree (node_modules: seconds to minutes), so the server
# answers after `detach_task` — the instant half — and runs `finish_removal` in the background.
# A force removal never fails (see _remove_files), so splitting it changes nothing but timing.
_removing: set[str] = set()


def detach_task(task_id: str) -> Task | None:
    """Phase 1 of a forced removal: forget the task (every task / chat list drops it at once).
    Returns it for `finish_removal`, or None if there was no such task."""
    task = registry.get_task(task_id)
    if not task:
        return None
    setuprun.forget(task_id)  # (stops a running setup first)
    _removing.add(task_id)  # until finish_removal: the branch can't be re-created on top of it
    registry.delete(task_id)
    return task


def finish_removal(task: Task) -> None:
    """Phase 2 (slow, blocking): stop the task's dev stack and delete its worktree + caches."""
    try:
        for svc in task.services:
            _teardown(svc)
        _remove_files(task, force=True)
    finally:
        _removing.discard(task.id)


# --- start / stop services (Phase 2) -----------------------------------------
def start_task(cfg: RepoConfig, task_id: str, only: set[str] | None = None) -> Task:
    task = registry.get_task(task_id)
    if not task:
        raise ValueError(f"unknown task '{task_id}'")
    if chat_archived(task):
        raise ArchivedChat(f"'{task_id}' is archived — unarchive its chat to start its dev stack (archiving stopped it and freed its ports)")
    setuprun.require_ready(task_id)  # never run servers against a half-installed tree (raises SetupRunning with the log path)
    ensure_dirs()
    # An archived task had its offset released (see `release_ports`); starting a stack needs one
    # back, or `{offset}`/`{backend_port}` render literally and the commands break.
    if not task.ports:
        task = reallocate_ports(cfg, task_id) or task
    # Tear down whatever we're about to replace (just the `only` services, else the whole stack)
    # BEFORE spawning its successor. The port kill alone isn't enough: a server that crashed during
    # startup but stayed alive (Django's autoreloader on an ImportError) never LISTENs, so
    # kill_port misses it — and with the supervisor restarting on a loop, every restart orphaned
    # one more (646 python procs / ~19 GB → swap exhaustion). `_teardown` also group-kills the
    # stored pid when this run spawned it. Other services stay running.
    for svc in task.services:
        if not only or svc.name in only:
            _teardown(svc)
    procs: list[ServiceProc] = []
    for svc in cfg.services:
        if only and svc.name not in only:
            continue
        ctx = _ctx(cfg, task)
        pid = process.spawn(
            _render(svc.command, ctx),
            _render(svc.cwd, ctx),
            {k: os.path.expandvars(_render(v, ctx)) for k, v in svc.env.items()},
            str(LOGS_DIR / f"{task.id}-{svc.name}.log"),
        )
        port = None
        if task.ports:
            port = {"backend": task.ports.backend, "frontend": task.ports.frontend}.get(svc.name)
        procs.append(
            ServiceProc(name=svc.name, pid=pid, port=port, health_url=_render(svc.health, ctx) if svc.health else None)
        )
    # When starting a subset, keep the services we didn't touch + the ones we just (re)started.
    task.services = ([s for s in task.services if s.name not in only] + procs) if only else procs
    task.state = TaskState.running
    return registry.upsert(task)


def _teardown(svc: ServiceProc) -> None:
    # Trust a stored pid only if THIS process spawned it: a pid recorded by an earlier
    # loom run may have been reused by an unrelated process by now (the reaper acts on
    # weeks-old records). For those, the port kill below — current LISTEN state — is the
    # safe teardown.
    if svc.pid and process.spawned_this_run(svc.pid):
        process.kill_group(svc.pid)
    if svc.port:
        process.kill_port(svc.port)


def stop_task(task_id: str) -> None:
    task = registry.get_task(task_id)
    if not task:
        return
    for svc in task.services:
        _teardown(svc)
    task.services = []
    if task.state == TaskState.running:
        task.state = TaskState.stopped
    registry.upsert(task)


def stop_services(task_id: str, names: set[str]) -> None:
    """Tear down just the named services; the rest of the task's stack keeps running."""
    task = registry.get_task(task_id)
    if not task:
        return
    for svc in task.services:
        if svc.name in names:
            _teardown(svc)
    task.services = [s for s in task.services if s.name not in names]
    registry.upsert(task)


# git_status + health probes are the bulk of `GET /api/tasks` — and with dozens of worktrees they
# were O(N) git shell-outs (3 spawns each) + HTTP health probes ON THE REQUEST PATH, every poll.
# That storm ran in the server threadpool and starved the asyncio loop that drives the terminal
# PTY (measured: /api/tasks taking 4–21s, with matching event-loop stalls → laggy typing).
#
# Now the probing runs OFF the request path: a background sweeper (server lifespan) calls
# refresh_status_all() every few seconds to warm this cache; refresh_status() (request path) only
# READS it and never shells out. So /api/tasks is just cache reads + a warm build_index.
_status_cache: dict[str, tuple[float, dict, dict]] = {}  # task_id -> (ts, git, {service: healthy})
# `git status` on these worktrees runs 0.5–9s each (large trees on disk), so re-probing all N every
# sweep would keep git churning the disk continuously. Skip any task whose cache is younger than
# this — the sweeper then only refreshes the stale ones each tick, spreading the load.
_MIN_REFRESH_AGE = 15.0


def _probe(task: Task, *, git: bool = True) -> None:
    """Liveness/health (+ optionally git) probe for one task → writes _status_cache. Runs on the
    background sweeper thread, never the request path. `git=False` skips the slow `git status`
    worktree walk and keeps whatever git value was last cached — used for running-but-not-open
    tasks, where we still want a live health dot but the branch/dirty state isn't worth re-walking."""
    for svc in task.services:
        alive = process.is_alive(svc.pid) if svc.pid else False
        svc.healthy = process.health_check(svc.health_url) if (alive and svc.health_url) else alive
    if git and Path(task.worktree_path).exists():
        git_val = wt.git_status(task.worktree_path)
    else:
        prev = _status_cache.get(task.id)
        git_val = prev[1] if prev else {}  # keep last-known git when not re-walking
    _status_cache[task.id] = (time.monotonic(), git_val, {s.name: s.healthy for s in task.services})


def _safe_probe(task: Task, *, git: bool = True) -> None:
    try:
        _probe(task, git=git)
    except Exception:  # noqa: BLE001 — one bad worktree must not stop the sweep
        pass


def sweep_status(tasks: list[Task], active_cwds: set[str], cold_batch: int = 3) -> None:
    """Background status sweep — the ONLY place `git status` runs (never the request path).

    The slow part is `git status`, which on these worktrees takes 0.5–9s each; re-walking all N
    every tick was the CPU/disk storm that starved the terminal loop. So we walk git only for
    worktrees with an **open terminal session** (`active_cwds`) — the ones you're actually looking
    at — throttled to `_MIN_REFRESH_AGE`. Running-but-not-open tasks get a cheap health-only refresh
    (dev-stack dot stays live) with NO git walk. Idle tasks get a one-time cold fill (`cold_batch`
    per sweep) so their cards aren't blank, then keep that value until you open them.

    Sequential on purpose — subprocess.run releases the GIL while git runs, so one-at-a-time lets
    the event loop breathe between spawns (a 12-wide fan-out was itself a GIL storm)."""
    now = time.monotonic()
    cold = 0
    for task in tasks:
        cached = _status_cache.get(task.id)
        fresh = cached is not None and now - cached[0] < _MIN_REFRESH_AGE
        if task.worktree_path in active_cwds:
            if not fresh:
                _safe_probe(task, git=True)  # open terminal → keep git fresh
        elif task.services:
            if not fresh:
                _safe_probe(task, git=False)  # running stack → health only, skip the slow git walk
        elif cached is None and cold < cold_batch:
            _safe_probe(task, git=True)  # idle + never probed → fill once so the card isn't blank
            cold += 1


def refresh_status(task: Task) -> dict:
    """Request path: return the sweeper's cached git status + apply cached service health. Never
    shells out. Returns {} (git unknown) until the first background sweep warms the cache — a
    brief cold-start window, not a per-request cost."""
    hit = _status_cache.get(task.id)
    if hit:
        _, git, health = hit
        for svc in task.services:
            svc.healthy = bool(health.get(svc.name, False))
        return git
    # Not warmed yet — cheap PID liveness only (no git subprocess, no HTTP health probe).
    for svc in task.services:
        svc.healthy = process.is_alive(svc.pid) if svc.pid else False
    return {}
