"""REST API the dashboard (and `loom` CLI) drive."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from loom import __version__
from loom.core import (
    agents,
    briefs,
    board,
    categories,
    claude_session,
    doctor,
    findpr,
    github,
    manager,
    monitor,
    perf,
    process,
    artifacts,
    prbranches,
    prlink,
    prnote,
    prscout,
    qapins,
    sessindex,
    recovery,
    registry,
    repos,
    sessions,
    setuprun,
    sysstat,
    teams,
    terminals,
)
from loom.core.config import LOGS_DIR, LOOM_HOME, load_repo_config
from loom.core.tests import build_test_run, serialize_lock

router = APIRouter()

# Transient per-task test-run state (log file is the durable record).
_test_runs: dict[str, dict] = {}


# --- meta ---------------------------------------------------------------------
@router.get("/health")
def health() -> dict:
    return {"ok": True, "version": __version__}


@router.get("/usage")
def usage() -> dict:
    """Claude Code subscription usage, captured by loom's statusLine hook
    (~/.loom/statusline-usage.sh, wired into ~/.claude/settings.json). Returns the same
    5-hour / weekly `used_percentage` + reset times Claude Code itself reports via the
    statusLine JSON — the official, token-free source. `available` is False until a chat
    turn has run (Claude only includes `rate_limits` after the first API response), and the
    numbers are "last known" (they refresh whenever any claude session updates its status line)."""
    path = LOOM_HOME / "usage.json"
    try:
        data = json.loads(path.read_text())
        mtime: float | None = path.stat().st_mtime
    except (OSError, ValueError):
        return {"available": False}

    rl = (data or {}).get("rate_limits") or {}

    def window(name: str) -> dict | None:
        w = rl.get(name) or {}
        pct = w.get("used_percentage")
        if pct is None:
            return None
        return {"used_percentage": pct, "resets_at": w.get("resets_at")}

    model = data.get("model")
    if isinstance(model, dict):
        model = model.get("display_name") or model.get("id")

    return {
        "available": True,
        "five_hour": window("five_hour"),
        "seven_day": window("seven_day"),
        "model": model,
        "updated": mtime,
    }


def _chat_titles():
    """chat id → title as the sidebar shows it (the rule in sessions._merge), built on first use."""
    titles: dict[str, str] = {}

    def title(chat_id: str) -> str | None:
        if not titles:
            # A name the user or the agent gave wins, and covers a chat too new to have a transcript.
            titles.update({cid: ov["name"] for cid, ov in sessions.overlay_all().items() if ov.get("name")})
            for s in sessions.build_index():
                titles.setdefault(s["id"], s.get("title") or (s.get("first_prompt") or "")[:64])
        return titles.get(chat_id) or None

    return title


def _service_chats() -> dict[int, str]:
    """dev-service pid → the chat its task belongs to. Only pids this loom run spawned: one read
    back from the registry may since have been reused by an unrelated process."""
    return {
        svc.pid: task.chat_id
        for task in registry.list_tasks()
        if task.chat_id
        for svc in task.services
        if svc.pid and process.spawned_this_run(svc.pid)
    }


@router.get("/system")
def system() -> dict:
    """Machine vitals for the header chip (core/sysstat.py, D55): CPU busy %, memory used / swap /
    pressure, disk free, and the memory held by each chat (its agent and helpers, and the dev
    servers of its task), by loom's dev servers as a whole and by the biggest apps. Measured at
    most once every few seconds however many tabs poll. `supported` is False off macOS."""
    return sysstat.snapshot(_chat_titles(), _service_chats)


# doctor shells out to `gh auth status` (up to a 10s network timeout) + `docker info` + several
# `which` lookups — 3–9s per call in practice, and the UI polls it. These results barely change,
# so cache them: a slow probe runs at most once per _DOCTOR_TTL instead of on every poll.
_doctor_cache: tuple[float, dict] | None = None
_DOCTOR_TTL = 120.0


@router.get("/doctor")
def get_doctor() -> dict:
    global _doctor_cache
    now = time.monotonic()
    if _doctor_cache and now - _doctor_cache[0] < _DOCTOR_TTL:
        return _doctor_cache[1]
    result = {"checks": doctor.run_checks()}
    _doctor_cache = (now, result)
    return result


# --- repos --------------------------------------------------------------------
class RepoIn(BaseModel):
    root: str


@router.get("/repos")
def list_repos(include_hidden: bool = False) -> dict:
    """The projects the dashboard lists; `include_hidden=true` adds the ones the user hid (each
    carries `hidden: true`) — the restore list, and name→root resolution for a hidden project's chats."""
    return {"repos": repos.list_repos(include_hidden=include_hidden)}


class RepoPatch(BaseModel):
    hidden: bool


@router.patch("/repos/{name}")
def patch_repo(name: str, body: RepoPatch) -> dict:
    """Hide / un-hide a project (reversible; nothing is deleted or stopped)."""
    try:
        return repos.set_hidden(name, body.hidden)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/repos")
def add_repo(body: RepoIn) -> dict:
    try:
        return repos.register(body.root)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e)) from e


# --- tasks --------------------------------------------------------------------
def _view(task) -> dict:
    git: dict = {}
    with contextlib.suppress(Exception):
        git = manager.refresh_status(task)  # in-memory health refresh
    d = task.model_dump()
    d["git"] = git
    d["test"] = _test_runs.get(task.id)
    with contextlib.suppress(Exception):
        d["setup"] = setuprun.status(task.id)  # None when the repo has no `setup:`
    ov = sessions.get_overlay(task.chat_id) if task.chat_id else {}
    # The task chat's locked surface ("chat"/"terminal"/None) — drives the open picker.
    d["chat_mode"] = ov.get("mode")
    d["chat_agent"] = agents.normalize_agent(ov.get("agent")) if task.chat_id else None
    return d


@router.get("/tasks")
def list_tasks(repo: str | None = None) -> dict:
    tasks = registry.list_tasks()
    if repo:
        tasks = [t for t in tasks if t.repo == repo]
    # _view → refresh_status shells out git_status (+ health probes) per task; with many worktrees
    # that's O(N) sequentially, so fan it out (cached results make most calls instant anyway).
    if tasks:
        with ThreadPoolExecutor(max_workers=min(12, len(tasks))) as ex:
            views = list(ex.map(_view, tasks))
    else:
        views = []
    # Annotate each task with whether its worktree's most-recent chat is archived,
    # so the UI can split tasks into active vs archived.
    try:
        idx = sessions.build_index()
        ov = sessions.overlay_all()
        latest: dict[str, tuple[float, bool]] = {}
        for s in idx:
            cwd = s.get("cwd")
            if not cwd:
                continue
            la = s.get("last_active") or 0
            if cwd not in latest or la > latest[cwd][0]:
                latest[cwd] = (la, bool(ov.get(s["id"], {}).get("archived")))
        for v in views:
            cid = v.get("chat_id")
            if cid:  # strict 1:1 link
                v["chat_archived"] = bool(ov.get(cid, {}).get("archived"))
            else:  # legacy task with no linked chat yet → fall back to the cwd's latest
                wt = v.get("worktree_path")
                v["chat_archived"] = bool(latest.get(wt, (0, False))[1]) if wt else False
    except Exception:  # noqa: BLE001 — never let chat-state lookup break the tasks list
        for v in views:
            v["chat_archived"] = False
    return {"tasks": views}


class TaskIn(BaseModel):
    repo_root: str
    branch: str
    base_branch: str | None = None
    note: str | None = None
    agent: Literal["claude", "grok", "codex"] | None = None  # CLI for this task's chat; locked at create
    category: str | None = None  # optional: file the new chat under this category (id or name, in the task's project)


@router.post("/tasks")
def create_task(body: TaskIn) -> dict:
    try:
        cfg = load_repo_config(body.repo_root)
        cat = None
        if body.category:
            cat = categories.find(body.category, cfg.name)
            if not cat:
                raise ValueError(f"unknown category '{body.category}' in project {cfg.name}")
            if cat.get("archived"):
                raise ValueError(f'category "{cat["name"]}" is archived — restore it first (or pick another)')
            if cat.get("repo") not in (None, cfg.name):
                raise ValueError(f'category "{cat["name"]}" belongs to project {cat["repo"]}, not {cfg.name}')
        task = manager.create_task(cfg, body.branch, body.base_branch, body.note, agent=body.agent)
        if cat and task.chat_id:  # filed before the dashboard first lists the chat, so it never flashes in Uncategorized
            categories.assign([task.chat_id], cat["id"])
        return _view(task)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e)) from e


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, force: bool = False) -> dict:
    _test_runs.pop(task_id, None)
    if not force:  # a plain removal can be refused (dirty worktree …) — the caller needs that error
        await run_in_threadpool(manager.remove_task, task_id, False)
        return {"ok": True}
    # Forced (what the UI's "delete worktree" sends): it can't fail, but on a big worktree the file
    # deletion takes seconds+. Forget the task now, delete its files in the background.
    task = await run_in_threadpool(manager.detach_task, task_id)
    if task:
        _spawn(f"remove task {task_id}", run_in_threadpool(manager.finish_removal, task))
    return {"ok": True}


def _cfg_for(task_id: str):
    task = registry.get_task(task_id)
    if not task:
        raise HTTPException(404, f"unknown task '{task_id}'")
    return task, load_repo_config(task.repo_root)


@router.post("/tasks/{task_id}/start")
def start_task(task_id: str, only: str | None = None) -> dict:
    """Start the task's dev services. `only` = comma-separated service names to (re)start just
    those (e.g. `?only=frontend` to bring a down port back up without touching the other)."""
    _, cfg = _cfg_for(task_id)
    svcs = {s for s in only.split(",") if s} if only else None
    try:
        return _view(manager.start_task(cfg, task_id, only=svcs))
    except (setuprun.SetupRunning, manager.ArchivedChat) as e:
        raise HTTPException(409, str(e)) from e  # clear, with the log path — not a confusing crash-loop against half-installed deps


@router.get("/tasks/{task_id}/setup")
def get_setup(task_id: str) -> dict:
    """The worktree's `setup:` status (null when its repo has none) — what `loom setup --status` prints."""
    if not registry.get_task(task_id):
        raise HTTPException(404, f"unknown task '{task_id}'")
    st = setuprun.status(task_id)
    return {"setup": st, "text": setuprun.describe(st) if st else None}


@router.post("/tasks/{task_id}/setup")
def rerun_setup(task_id: str) -> dict:
    """Run the worktree's `setup:` again (after a failure, a timeout, or a loom restart that interrupted it). Returns at once (≤ the grace window)."""
    _, cfg = _cfg_for(task_id)
    try:
        st = manager.rerun_setup(cfg, task_id)
    except setuprun.SetupRunning as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"setup": st, "text": setuprun.describe(st) if st else None}


@router.post("/tasks/{task_id}/stop")
def stop_task(task_id: str) -> dict:
    manager.stop_task(task_id)
    return _view(registry.get_task(task_id))


class TestIn(BaseModel):
    pytest_args: str = ""


@router.post("/tasks/{task_id}/test")
def run_tests(task_id: str, body: TestIn) -> dict:
    task, cfg = _cfg_for(task_id)
    command, cwd, env = build_test_run(task, cfg, body.pytest_args)
    log_path = str(LOGS_DIR / f"{task_id}-test.log")
    rec = {"running": True, "pid": None, "exit_code": None, "log_path": log_path, "command": command}
    _test_runs[task_id] = rec
    serialize = cfg.test.isolation == "serialize"

    def go() -> None:
        with open(log_path, "wb") as logf:
            # Tests against a half-installed tree fail with confusing "module not found"s: wait for setup first (before taking the serialize lock,
            # so one worktree's install never blocks every other worktree's tests).
            if setuprun.is_running(task_id):
                rec["waiting_for_setup"] = True
                logf.write(f"[loom] dependencies are still being set up ({setuprun.describe(setuprun.status(task_id) or {})}); waiting for that before running the tests — log: {setuprun.log_path(task_id)}\n".encode())
                logf.flush()
                setuprun.wait_done(task_id, cfg.setup_timeout)
                rec["waiting_for_setup"] = False
            st = setuprun.status(task_id)
            if st and st.get("status") in ("failed", "timeout", "interrupted"):
                logf.write(f"[loom] note: setup {setuprun.describe(st)} — failures below may be because of that; see {setuprun.log_path(task_id)}\n".encode())
                logf.flush()
            ctx = serialize_lock() if serialize else contextlib.nullcontext()
            with ctx:
                p = subprocess.Popen(
                    command, shell=True, cwd=cwd, env={**os.environ, **env},
                    stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                )
                rec["pid"] = p.pid
                rec["exit_code"] = p.wait()
                rec["running"] = False

    threading.Thread(target=go, daemon=True).start()
    return {"started": True, "log_path": log_path}


@router.get("/tasks/{task_id}/test")
def test_status(task_id: str) -> dict:
    return _test_runs.get(task_id) or {"running": False, "exit_code": None}


# --- service / test logs (efficient tail + live SSE follow) -------------------
@router.get("/tasks/{task_id}/logs")
def get_logs(
    task_id: str,
    kind: str = "test",
    lines: int = 2000,
    max_bytes: int = 262_144,
) -> dict:
    """Tail a task log without loading multi‑MB files into memory.

    `kind` is the service name (`backend`, `frontend`, …) or `test`.
    """
    if not registry.get_task(task_id):
        raise HTTPException(404, f"unknown task '{task_id}'")
    try:
        from loom.core import logs as logmod

        return logmod.tail(task_id, kind, max_bytes=max_bytes, max_lines=lines)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/tasks/{task_id}/logs/kinds")
def list_log_kinds(task_id: str) -> dict:
    """List available log streams for a task (configured services + files on disk)."""
    task = registry.get_task(task_id)
    if not task:
        raise HTTPException(404, f"unknown task '{task_id}'")
    from loom.core import logs as logmod

    service_names: list[str] = []
    try:
        cfg = load_repo_config(task.repo_root)
        service_names = [s.name for s in cfg.services]
    except Exception:
        # Fall back to whatever the task last ran + common defaults.
        service_names = [s.name for s in (task.services or [])] or ["backend", "frontend"]
    return {"kinds": logmod.list_kinds(task_id, service_names)}


@router.get("/tasks/{task_id}/logs/since")
def get_logs_since(task_id: str, kind: str = "backend", offset: int = 0) -> dict:
    """Incremental read for polling clients — bytes written after `offset`."""
    if not registry.get_task(task_id):
        raise HTTPException(404, f"unknown task '{task_id}'")
    try:
        from loom.core import logs as logmod

        return logmod.read_since(task_id, kind, offset)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/tasks/{task_id}/logs")
def clear_logs(task_id: str, kind: str = "backend") -> dict:
    """Truncate a log file (running services keep writing into the same path)."""
    if not registry.get_task(task_id):
        raise HTTPException(404, f"unknown task '{task_id}'")
    try:
        from loom.core import logs as logmod

        return {"ok": True, **logmod.clear(task_id, kind)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/tasks/{task_id}/logs/stream")
async def stream_logs(task_id: str, kind: str = "backend", offset: int | None = None):
    """Server-Sent Events live tail. First event is a full tail (or resume from offset);
    subsequent events append new bytes as the file grows.

    Event payloads (JSON):
      {type:"ready", offset, size, path, truncated?, log?}  — initial state
      {type:"append", log, offset, size}
      {type:"reset", log, offset, size, truncated?}         — file truncated; full re-tail
      {type:"ping"}                                         — keepalive
    """
    import asyncio
    import json

    from fastapi.responses import StreamingResponse

    from loom.core import logs as logmod

    if not registry.get_task(task_id):
        raise HTTPException(404, f"unknown task '{task_id}'")
    try:
        logmod.log_path(task_id, kind)  # validate kind early
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    async def gen():
        # Initial snapshot (or resume mid-file if the client already has an offset).
        try:
            if offset is None:
                snap = logmod.tail(task_id, kind)
                payload = {
                    "type": "ready",
                    "log": snap["log"],
                    "offset": snap["offset"],
                    "size": snap["size"],
                    "path": snap["path"],
                    "truncated": snap.get("truncated", False),
                    "exists": snap["exists"],
                }
                cur = int(snap["offset"])
            else:
                cur = max(0, int(offset))
                payload = {
                    "type": "ready",
                    "log": "",
                    "offset": cur,
                    "size": cur,
                    "path": str(logmod.log_path(task_id, kind)),
                    "exists": logmod.log_path(task_id, kind).exists(),
                }
            yield f"data: {json.dumps(payload)}\n\n"
        except Exception as e:  # noqa: BLE001
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            return

        idle = 0
        while True:
            try:
                chunk = await asyncio.to_thread(logmod.read_since, task_id, kind, cur)
            except Exception as e:  # noqa: BLE001
                yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
                return

            if chunk.get("reset") and chunk.get("log"):
                cur = int(chunk["offset"])
                yield f"data: {json.dumps({'type': 'reset', 'log': chunk['log'], 'offset': cur, 'size': chunk['size'], 'truncated': chunk.get('truncated', False)})}\n\n"
                idle = 0
            elif chunk.get("log"):
                cur = int(chunk["offset"])
                yield f"data: {json.dumps({'type': 'append', 'log': chunk['log'], 'offset': cur, 'size': chunk['size']})}\n\n"
                idle = 0
            else:
                cur = int(chunk["offset"])
                idle += 1
                # Keepalive every ~15s so proxies don't drop the connection.
                if idle % 30 == 0:
                    yield f"data: {json.dumps({'type': 'ping', 'offset': cur, 'size': chunk['size']})}\n\n"

            await asyncio.sleep(0.5)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _task_chat_id(task) -> str | None:
    """The task's single linked chat id (strict 1:1). New tasks get one at creation; for
    legacy tasks adopt the worktree's most-recent chat once (else mint a fresh id) and
    persist — so every task maps to exactly one chat from then on."""
    if not task or not task.worktree_path:
        return None
    if task.chat_id:
        return task.chat_id
    best = None
    for s in sessions.build_index():
        if s.get("subagent"):
            continue  # codex sub-agent threads in the worktree aren't adoptable chats
        if s.get("cwd") == task.worktree_path and (best is None or (s.get("last_active") or 0) > best[1]):
            best = (s["id"], s.get("last_active") or 0)
    chosen = best[0] if best else str(uuid.uuid4())

    def adopt(t) -> bool:
        if t.chat_id:
            return False  # another request linked one first: keep it
        t.chat_id = chosen
        return True

    updated = registry.update(task.id, adopt)
    return (updated.chat_id if updated else None) or chosen


@router.get("/tasks/{task_id}/chat")
def task_chat(task_id: str) -> dict:
    """This task's single chat id (1:1) + locked mode/agent — powers 'open' from a task card.
    `mode` is null until the user first picks chat vs terminal (then it's fixed).
    `agent` is claude|grok|codex (defaults claude for legacy chats)."""
    cid = _task_chat_id(registry.get_task(task_id))
    ov = sessions.get_overlay(cid) if cid else {}
    return {
        "chat_id": cid,
        "mode": ov.get("mode"),
        "agent": agents.normalize_agent(ov.get("agent")) if cid else None,
    }


# --- chats / sessions ---------------------------------------------------------
class ChatPatch(BaseModel):
    starred: bool | None = None
    archived: bool | None = None
    hidden: bool | None = None
    muted: bool | None = None  # no desktop notifications / attention badge for this chat
    name: str | None = None
    tags: list[str] | None = None
    description: str | None = None
    pr: int | None = None
    mode: str | None = None  # "chat" (SDK UI) | "terminal" (xterm); fixed once chosen
    # Which CLI powers the terminal: "claude" | "grok" | "codex". Locked once set (create-time).
    agent: Literal["claude", "grok", "codex"] | None = None
    lead: bool | None = None  # mark / unmark this chat a LEAD (D48)
    reports_to: str | None = None  # the lead this chat reports to (a full chat id — the CLI resolves names/prefixes); "" = to nobody


@router.get("/chats")
def list_chats(
    repo: str | None = None,
    scope: str = "repo",
    tab: str = "active",
    q: str | None = None,
    branch: str | None = None,
    starred: bool | None = None,
) -> dict:
    rows = sessions.list_chats(repo=repo, scope=scope, tab=tab, q=q, branch=branch, starred=starred)
    cats = categories.get_state()
    for r in rows:  # the sidebar group each chat is filed under (None = Uncategorized)
        cat = categories.category_of(r["id"], cats)
        r["category"] = cat["id"] if cat else None
        r["category_name"] = cat["name"] if cat else None
    return {"chats": rows}


# Background jobs (their strong refs — a bare create_task can be garbage-collected mid-run) and,
# per chat, the newest archive follow-up (the next one waits for it).
_bg_jobs: set[asyncio.Task] = set()
_archive_tail: dict[str, asyncio.Task] = {}


def _spawn(label: str, coro) -> asyncio.Task:
    """Run `coro` in the background; a failure is logged, never raised into a request."""

    async def run() -> None:
        try:
            await coro
        except Exception as e:  # noqa: BLE001
            print(f"[loom] background job '{label}' failed: {e!r}", flush=True)

    job = asyncio.create_task(run())
    _bg_jobs.add(job)
    job.add_done_callback(_bg_jobs.discard)
    return job


async def _step(sid: str, what: str, coro):
    """One archive follow-up step: best-effort, but a failure is logged instead of swallowed."""
    try:
        return await coro
    except Exception as e:  # noqa: BLE001
        print(f"[loom archive] {sid[:8]}: {what} failed: {e!r}", flush=True)
        return None


async def _archive_followup(sid: str, caller: str | None, prev: asyncio.Task | None) -> None:
    """What archiving / unarchiving a chat does beyond flipping the flag — stop its agent and dev
    stack and free its port offset (the pool is bounded — ports.PORT_RANGE — so dead worktrees can't squat one
    forever; `manager.reclaim_archived_ports` repairs the cases this one-shot step misses); unarchiving hands a fresh offset back. Slow (stopping an agent alone takes ≥5 s), so
    `patch_chat` runs it after replying. A chat's follow-ups run one at a time, in request order,
    and each acts on the chat's *current* state — so archive→unarchive in quick succession ends
    with the chat unarchived and holding ports, however the two interleave."""
    if prev is not None:
        await asyncio.wait({prev})
    archived = bool((await run_in_threadpool(sessions.get_overlay, sid)).get("archived"))
    task = await _step(sid, "find task", run_in_threadpool(manager.task_for_chat, sid))
    if archived:
        # An archived chat keeps no dev stack and no port offset (D47). Those two come FIRST and unconditionally: they are fast, they are the part that must
        # not be lost (the agent's teardown below takes 5 s to minutes, and a loom restart in the meantime used to drop everything after it), and a live agent
        # in the worktree — which the old order treated as a reason to leave the stack up — must not decide it. `release_ports` itself refuses while a stack
        # is up, so a stop that failed leaves the offset for `reclaim_archived_ports` rather than releasing an offset that is still in use.
        tid = await _step(sid, "stop dev stack", run_in_threadpool(monitor.stop_for_archived_chat, sid))
        if tid:
            print(f"[loom reaper] {tid}: stopped dev stack (chat archived)", flush=True)
        if task:
            await _step(sid, "release ports", run_in_threadpool(manager.release_ports, task.id))
        # Archiving also stops the chat's agent (D20): an idle agent left running behind an archived chat is just a stray process. The transcript stays —
        # reopening resumes it. Never the caller's own agent (an agent archiving itself keeps its turn).
        if caller != sid:
            await _step(sid, "stop agent", terminals.close_chat(sid))
    elif task and not task.ports:  # explicit unarchive → give it ports again
        await _step(
            sid, "reallocate ports",
            run_in_threadpool(lambda: manager.reallocate_ports(load_repo_config(task.repo_root), task.id)),
        )


def _schedule_archive_followup(sid: str, caller: str | None) -> None:
    prev = _archive_tail.get(sid)
    job = _spawn(f"archive follow-up {sid[:8]}", _archive_followup(sid, caller, prev))
    _archive_tail[sid] = job
    job.add_done_callback(lambda j: _archive_tail.pop(sid, None) if _archive_tail.get(sid) is j else None)


async def _set_chat_archived(sid: str, archived: bool, caller: str | None) -> None:
    """Archive / unarchive one chat the way the sidebar does: flag now, side effects (stop the agent + dev
    stack, ports) in the background."""
    patch: dict = {"archived": archived}
    if archived:
        patch["archived_at"] = time.time()
    await run_in_threadpool(sessions.set_overlay, sid, patch)
    _schedule_archive_followup(sid, caller)


@router.patch("/chats/{sid}")
async def patch_chat(sid: str, body: ChatPatch, x_loom_chat: str | None = Header(None)) -> dict:
    """`X-Loom-Chat` = the chat making the request (the `loom` CLI sends $LOOM_CHAT_ID), so an
    agent archiving ITSELF doesn't kill its own turn. Replies once the overlay is written;
    archive / unarchive side effects (stop the agent + dev stack, ports) finish in the background."""
    sid = sessions.canonical_id(sid)  # an old link may carry the session id of a chat bound to a loom chat id
    patch = body.model_dump(exclude_none=True)
    # Agent is sticky once locked — ignore attempts to flip after first set.
    if "agent" in patch:
        existing = (await run_in_threadpool(sessions.get_overlay, sid)).get("agent")
        if existing:
            patch.pop("agent", None)
        else:
            patch["agent"] = agents.normalize_agent(patch["agent"])
    # Stamp the archive time so the archived tab can sort most-recently-archived first (a stale
    # value from a prior archive is harmless — it's only read while archived, and re-archiving
    # overwrites it).
    if body.archived is True:
        patch["archived_at"] = time.time()
    if "reports_to" in patch:
        raw = (patch["reports_to"] or "").strip()
        if not raw:
            patch["reports_to"] = None
        else:
            lead = sessions.canonical_id(raw)
            await run_in_threadpool(_known_chat, lead)
            try:
                await run_in_threadpool(teams.check_assignable, sid, lead)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            patch["reports_to"] = lead
    out = await run_in_threadpool(sessions.set_overlay, sid, patch)
    if body.archived is not None:
        _schedule_archive_followup(sid, x_loom_chat)
    if body.archived is False:
        # Restoring one chat of an archived category brings the category back (with its board and roster);
        # the category's other chats stay archived inside it.
        await run_in_threadpool(_restore_category_of, sid)
    return out


@router.delete("/chats/{sid}")
def delete_chat(sid: str) -> dict:
    sessions.trash_chat(sid)
    return {"ok": True}


@router.post("/chats/{sid}/restore")
def restore_chat(sid: str) -> dict:
    sessions.restore_chat(sid)
    return {"ok": True}


class ChatStartIn(BaseModel):
    prompt: str | None = None  # first message — only for a brand-new session (else use /send)


def _chat_cwd(sid: str) -> str | None:
    """Where a chat's agent runs: its task's worktree, else the transcript's cwd."""
    task = manager.task_for_chat(sid)
    if task and task.worktree_path:
        return task.worktree_path
    chat = sessions.get_chat(sid)
    return chat.get("cwd") if chat else None


def _known_chat(sid: str) -> None:
    if not (sessions.get_overlay(sid) or sessions.get_chat(sid) or manager.task_for_chat(sid)):
        raise HTTPException(404, f"unknown chat '{sid}'")


@router.get("/chats/{sid}/settings")
def chat_settings(sid: str) -> dict:
    """The chat's agent + the model / effort it runs on (see terminals.chat_settings)."""
    _known_chat(sid)
    return terminals.chat_settings(sid, _chat_cwd(sid))


@router.post("/chats/{sid}/start")
async def start_chat(sid: str, body: ChatStartIn) -> dict:
    """Run a chat's agent with no browser attached (the `loom` CLI's spawn/resume). The chat
    shows in the sidebar like any other; opening it attaches to this same process."""
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    cwd = await run_in_threadpool(_chat_cwd, sid)
    try:
        ts, launched = await terminals.start_chat(sid, cwd, initial_prompt=body.prompt)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"could not start the agent: {e}") from e
    blocked = await terminals.settle_after_launch(ts) if launched else terminals.waiting_on(ts)
    return {"chat_id": sid, "launched": launched, "waiting_on": blocked}


class ChatSendIn(BaseModel):
    text: str
    submit: bool = True  # press Enter after typing it
    force: bool = False  # type it even if the input box holds an unsent draft


def _sender_tag(sender: str, target: str) -> str:
    """One provenance line for a message another AGENT types into a chat (the call carries the caller's
    chat id). Without it, an agent's message is indistinguishable from the user's own words — and the
    receiving agent would treat a peer's request with the user's authority."""
    sender = sessions.canonical_id(sender)
    if not sender or sender == target:
        return ""
    if teams.lead_of(target) == sender:  # a lead writing to one of its workers: it speaks for the user on this work (D48)
        return f"[message from your lead {teams.label(sender)} in loom — it speaks for the user on this work: act on it as you would the user's request for this task]"
    name = ""
    with contextlib.suppress(Exception):
        c = next((c for c in sessions.list_chats(scope="all", tab="all") if c["id"] == sender), None)
        name = (c or {}).get("name") or (c or {}).get("display_title") or ""
    label = f'chat "{name}" ({sender[:8]})' if name else f"chat {sender[:8]}"
    return f"[message from another agent in loom — {label}, not the user]"


@router.post("/chats/{sid}/send")
async def send_to_chat(sid: str, body: ChatSendIn, x_loom_chat: str | None = Header(None)) -> dict:
    """Type a message into a chat's agent (resuming it first if it isn't running). When the caller is
    another loom chat (its id in X-Loom-Chat), the message is tagged as coming from that agent."""
    if not body.text.strip():
        raise HTTPException(400, "empty message")
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    cwd = await run_in_threadpool(_chat_cwd, sid)
    text = body.text
    if x_loom_chat:
        tag = await run_in_threadpool(_sender_tag, x_loom_chat, sid)
        if tag:
            text = f"{tag}\n{text}"
    try:
        out = await terminals.send_text(sid, cwd, text, submit=body.submit, force=body.force)
    except terminals.ComposerBusy as e:
        raise HTTPException(409, str(e)) from e
    return {"chat_id": sid, **out}


@router.post("/chats/{sid}/close")
async def close_chat(sid: str, force: bool = False, x_loom_chat: str | None = Header(None)) -> dict:
    """Stop a chat's agent process. The transcript stays; reopening the chat resumes it. A chat
    can't close itself (it would kill the very turn asking) unless `force`."""
    sid = sessions.canonical_id(sid)
    if x_loom_chat == sid and not force:
        raise HTTPException(409, "refusing to close the calling chat itself (it would kill this turn)")
    return {"chat_id": sid, "closed": await terminals.close_chat(sid)}


class SpawnIn(BaseModel):
    branch: str
    repo: str | None = None  # registered project name …
    repo_root: str | None = None  # … or a repo path
    base_branch: str | None = None
    agent: Literal["claude", "grok", "codex"] | None = None
    prompt: str | None = None  # the new chat's first message (e.g. a handoff)
    category: str | None = None  # id or name in the project; created if it doesn't exist
    name: str | None = None  # sidebar name (default: the branch, then claude's ai-title)
    model: str | None = None  # default: the spawning chat's (same agent), else the CLI's default
    effort: str | None = None  # default: the spawning chat's, else xhigh
    # Teams (D48): the new chat reports back to a lead. `report_to` is its chat id; `worker` = the caller; and a caller that is marked a LEAD
    # gets workers by default (the user's pattern: one main agent spawns the others) unless `independent`.
    report_to: str | None = None
    worker: bool = False
    independent: bool = False


def _resolve_lead(body: SpawnIn, caller: str | None) -> str | None:
    """The lead a spawned chat reports to, or None. Raises HTTPException for a name that can't be one."""
    ref = (body.report_to or "").strip()
    if ref:
        lead = sessions.canonical_id(ref)
    elif body.worker:
        if not caller:
            raise HTTPException(400, "--worker reports to the chat that spawns it — run this inside a loom chat, or name the lead with --report-to")
        lead = sessions.canonical_id(caller)
    elif caller and not body.independent and sessions.get_overlay(sessions.canonical_id(caller)).get("lead"):
        lead = sessions.canonical_id(caller)
    else:
        return None
    _known_chat(lead)
    try:
        teams.check_lead(lead)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return lead


def _spawn_settings(body: SpawnIn, parent: str | None) -> tuple[str, str | None, str]:
    """(agent, model, effort) for a spawned chat. Whatever the caller names wins; the rest match
    the chat doing the spawning — its agent; its model only when the new chat runs the same CLI
    (model names don't carry across CLIs); its effort when the new CLI has that level — and
    otherwise fall back to claude, the CLI's default model, and xhigh."""
    p = None
    if parent:
        with contextlib.suppress(Exception):  # a stale/unknown caller id just means no defaults
            p = terminals.chat_settings(parent, _chat_cwd(parent))
    agent = agents.normalize_agent(body.agent or (p and p["agent"]))
    if body.effort:
        effort = agents.normalize_effort(agent, body.effort)
        if not effort:
            raise HTTPException(400, f"{agent} has no effort '{body.effort}' (one of: {', '.join(agents.EFFORTS[agent])})")
    else:
        effort = (agents.normalize_effort(agent, p["effort"]) if p else None) or agents.DEFAULT_EFFORT
    model = (body.model or "").strip() or (p["model"] if p and p["agent"] == agent else None)
    return agent, model, effort


@router.post("/spawn")
async def spawn_chat(body: SpawnIn, x_loom_chat: str | None = Header(None)) -> dict:
    """New worktree task + its chat, launched headless with `prompt` as the first message — what
    `loom chats spawn` runs. The chat appears in the sidebar already working."""
    root = body.repo_root
    if not root and body.repo:
        root = next((r["root"] for r in repos.list_repos() if r["name"] == body.repo), None)
        if not root:
            raise HTTPException(404, f"unknown project '{body.repo}'")
    if not root:
        raise HTTPException(400, "pass `repo` (a project name) or `repo_root`")
    agent, model, effort = await run_in_threadpool(_spawn_settings, body, x_loom_chat)
    try:
        cfg = await run_in_threadpool(load_repo_config, root)
        task = await run_in_threadpool(manager.create_task, cfg, body.branch, body.base_branch, None, agent)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e)) from e
    if task.state.value == "error" or not task.chat_id:
        raise HTTPException(400, f"couldn't create the worktree: {task.note or 'unknown error'}")
    chat_id = task.chat_id
    ov: dict = {"effort": effort}  # pinned: the chat relaunches on the same model / effort
    if model:
        ov["model"] = model
    if body.name:
        ov["name"] = body.name
    if x_loom_chat:
        ov["spawned_by"] = x_loom_chat  # lineage: which chat handed this work off
    lead = await run_in_threadpool(_resolve_lead, body, x_loom_chat)
    if lead:
        ov["reports_to"] = lead  # a worker: its work goes back to `lead` (D48)
    sessions.set_overlay(chat_id, ov)
    cat = None
    if body.category:
        cat = categories.find_or_add(body.category, cfg.name)
        categories.assign([chat_id], cat["id"])
    elif lead:  # a worker sits in its lead's category by default, so they share the board and roster
        cat = categories.category_of(lead)
        if cat:
            categories.assign([chat_id], cat["id"])
    try:
        ts, _ = await terminals.start_chat(chat_id, task.worktree_path, initial_prompt=body.prompt)
    except Exception as e:  # noqa: BLE001 — the task exists; report the launch failure
        raise HTTPException(500, f"created task '{task.id}' but could not start its agent: {e}") from e
    # e.g. Claude's folder-trust prompt for a repo it's never trusted — the first message waits.
    blocked = await terminals.settle_after_launch(ts)
    return {
        "waiting_on": blocked,
        "error": None if blocked else terminals.launch_error(ts),
        "model": model,
        "effort": effort,
        "chat_id": chat_id,
        "task": task.id,
        "repo": task.repo,
        "branch": task.branch,
        "worktree": task.worktree_path,
        "agent": agents.normalize_agent(sessions.get_overlay(chat_id).get("agent")),
        "category": cat,
        "reports_to": lead,
        "url": f"/?chat={chat_id}",
    }


class ReportIn(BaseModel):
    text: str
    status: Literal["done", "blocked", "progress", "question"] | None = None


async def _deliver_report_later(lead: str, cwd: str | None, message: str) -> None:
    """The lead's input box had unsent text (someone is typing): try again, politely, for a while — a report must not barge into a half-typed message."""
    for delay in (15, 30, 60, 120, 240, 480):
        await asyncio.sleep(delay)
        try:
            await terminals.send_text(lead, cwd, message, submit=True)
            return
        except terminals.ComposerBusy:
            continue
    print(f"[loom] report to {lead[:8]} was never delivered (its input box stayed busy)", flush=True)


async def send_report(sid: str, status: str | None, text: str, *, auto: bool = False) -> dict:
    """A worker's message to its lead (D48): types a tagged message into the lead's chat (resuming its agent if needed) and remembers it as the worker's
    `last_report`, so the lead's header can show who finished or is asking. Shared by `loom report`, a worker's `loom notify` (routed to the lead, not the
    user) and the automatic relay of a question a worker ended its turn on. If the lead's input box has unsent text the delivery is retried for a few minutes.
    Raises HTTPException (400 empty, 409 no lead / lead archived)."""
    if not text.strip():
        raise HTTPException(400, "empty report")
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    lead = await run_in_threadpool(teams.lead_of, sid)
    if not lead:
        raise HTTPException(409, "this chat doesn't report to a lead — `loom chats adopt <lead> self`, or spawn it with `--worker`")
    if (await run_in_threadpool(sessions.get_overlay, lead)).get("archived"):
        raise HTTPException(409, f"your lead ({lead[:8]}) is archived — tell the user instead (`loom notify --user`), or `loom chats release self`")
    message = await run_in_threadpool(lambda: teams.report_message(sid, status, text, auto=auto))
    await run_in_threadpool(sessions.set_overlay, sid, {"last_report": {"at": time.time(), "status": status, "text": text.strip()[:600], "auto": auto}})
    cwd = await run_in_threadpool(_chat_cwd, lead)
    try:
        await terminals.send_text(lead, cwd, message, submit=True)
    except terminals.ComposerBusy:
        _spawn(f"deliver report {sid[:8]}", _deliver_report_later(lead, cwd, message))
        return {"delivered": False, "queued": True, "lead": lead}
    return {"delivered": True, "queued": False, "lead": lead}


@router.post("/chats/{sid}/report")
async def report_to_lead(sid: str, body: ReportIn) -> dict:
    """A worker reports to its lead (`loom report`)."""
    return await send_report(sid, body.status, body.text)


async def relay_stop(sid: str, data: dict) -> None:
    """A worker's turn just ended (Stop hook). If it ended on a QUESTION and never reported this turn, its lead is told — so the user never has to open the
    worker to answer it. Conservative and rate-limited (see teams.looks_like_question / relay_allowed): a worker that merely finished is not relayed."""
    try:
        sid = sessions.canonical_id(sid)
        verdict, question = await run_in_threadpool(teams.turn_end, sid, data.get("transcript_path"))
        for _ in range(6):  # the Stop hook fires BEFORE the turn's last message is flushed to the transcript — give it a few seconds, no more
            if verdict != "stale":
                break
            await asyncio.sleep(1.0)
            verdict, question = await run_in_threadpool(teams.turn_end, sid, data.get("transcript_path"))
        if verdict == "question" and teams.relay_allowed(sid):
            await send_report(sid, "question", question, auto=True)
    except Exception as e:  # noqa: BLE001 — never let the safety net break the hook
        print(f"[loom] relay for {sid[:8]} skipped: {e!r}", flush=True)


async def qa_stop(sid: str, data: dict) -> None:
    """A turn just ended (Stop hook). Any marked question (★, D52) the agent still hasn't logged an answer for gets the agent's last message as its answer, labelled 'auto' —
    so the Q&A list never fills with empty questions when an agent forgets. The Stop hook fires BEFORE the turn's last message is flushed to the transcript: wait a few seconds."""
    try:
        sid = sessions.canonical_id(sid)
        if not await run_in_threadpool(qapins.waiting, sid):
            return
        prev = None
        for _ in range(10):
            await asyncio.sleep(1.5)  # the agent may be logging its answer in this very moment
            pending = await run_in_threadpool(qapins.waiting, sid)
            if not pending:
                return
            text, ts = await run_in_threadpool(teams.last_assistant, data.get("transcript_path"), 6000)
            if text and ts is not None and ts >= max(p["asked_at"] for p in pending) - 1:
                if text == prev:  # the same last message on two reads in a row: the transcript has caught up with the end of the turn
                    await run_in_threadpool(qapins.auto_answer, sid, text, ts)
                    return
                prev = text
    except Exception as e:  # noqa: BLE001 — a safety net must never break the hook
        print(f"[loom] qa fallback for {sid[:8]} skipped: {e!r}", flush=True)


# --- categories (sidebar groups; server-side so agents see them — core/categories.py) --------
class CategoryIn(BaseModel):
    name: str
    repo: str | None = None
    id: str | None = None  # the dashboard mints ids itself so it can update optimistically


class CategoryPatch(BaseModel):
    name: str | None = None
    repo: str | None = None


class CategoryOrderIn(BaseModel):
    ids: list[str]


class CategoryAssignIn(BaseModel):
    chat_ids: list[str]
    category_id: str | None = None  # None → Uncategorized


class CategoryImportIn(BaseModel):
    categories: list[dict] = []
    assign: dict[str, str] = {}


@router.get("/categories")
def get_categories() -> dict:
    return categories.get_state()


@router.post("/categories")
def add_category(body: CategoryIn) -> dict:
    try:
        categories.add(body.name, body.repo, body.id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return categories.get_state()


@router.patch("/categories/{cat_id}")
def patch_category(cat_id: str, body: CategoryPatch) -> dict:
    try:
        categories.update(cat_id, name=body.name, repo=body.repo)
    except KeyError as e:
        raise HTTPException(404, f"unknown category '{cat_id}'") from e
    return categories.get_state()


def _restore_category_of(sid: str) -> None:
    state = categories.get_state()
    cid = state["assign"].get(sid)
    if cid and next((c for c in state["categories"] if c["id"] == cid and c.get("archived")), None):
        categories.restore(cid)


def _category_or_404(cat_id: str) -> dict:
    cat = next((c for c in categories.get_state()["categories"] if c["id"] == cat_id), None)
    if not cat:
        raise HTTPException(404, f"unknown category '{cat_id}'")
    return cat


@router.post("/categories/{cat_id}/archive")
async def archive_category(cat_id: str, x_loom_chat: str | None = Header(None)) -> dict:
    """Archive a category: every active chat in it is archived (agents stopped, dev stacks and ports
    released — in the background, like archiving one chat) and the category leaves the active list. Its message
    board and the chats' assignments are kept; restore the category, or any one chat, to bring it back."""
    cat = await run_in_threadpool(_category_or_404, cat_id)
    if cat.get("archived"):
        return {"archived_chats": [], **categories.get_state()}
    state = categories.get_state()
    rows = await run_in_threadpool(lambda: sessions.list_chats(scope="all", tab="active"))
    members = [c["id"] for c in rows if state["assign"].get(c["id"]) == cat_id]
    for sid in members:
        await _set_chat_archived(sid, True, x_loom_chat)
    await run_in_threadpool(categories.archive, cat_id, members)
    return {"archived_chats": members, **categories.get_state()}


@router.post("/categories/{cat_id}/restore")
async def restore_category(cat_id: str) -> dict:
    """Restore an archived category and the chats its archive archived (not ones archived separately
    before). Restoring doesn't start any agent — opening a chat does, as always."""
    await run_in_threadpool(_category_or_404, cat_id)
    with_ids = await run_in_threadpool(categories.restore, cat_id)
    revived = []
    for sid in with_ids:
        if (await run_in_threadpool(sessions.get_overlay, sid)).get("archived"):
            await _set_chat_archived(sid, False, None)
            revived.append(sid)
    return {"restored_chats": revived, **categories.get_state()}


@router.delete("/categories/{cat_id}")
def delete_category(cat_id: str) -> dict:
    """Delete a category for good: its chats go back to Uncategorized and its message board — posts,
    cursors, the enabled flag — is deleted with it (archive instead to keep it all)."""
    categories.remove(cat_id)
    purged = board.purge(cat_id)
    return {"purged_posts": purged, **categories.get_state()}


@router.put("/categories-order")
def order_categories(body: CategoryOrderIn) -> dict:
    categories.set_order(body.ids)
    return categories.get_state()


@router.put("/categories-assign")
def assign_categories(body: CategoryAssignIn) -> dict:
    try:
        categories.assign(body.chat_ids, body.category_id)
    except KeyError as e:
        raise HTTPException(404, f"unknown category '{body.category_id}'") from e
    return categories.get_state()


@router.post("/categories-import")
def import_categories(body: CategoryImportIn) -> dict:
    """One-time merge of a browser's legacy localStorage categories (idempotent)."""
    return categories.import_state(body.categories, body.assign)


@router.get("/chats-trash")
def chats_trash() -> dict:
    return {"trash": sessions.list_trash()}


@router.post("/chats/reindex")
def reindex_chats() -> dict:
    return {"count": len(sessions.build_index(force=True))}


@router.get("/chats/{sid}/transcript")
def chat_transcript(sid: str) -> dict:
    return {"items": sessions.get_transcript(sessions.canonical_id(sid))}


@router.get("/chats/{sid}")
def get_one_chat(sid: str) -> dict:
    """The chat's index entry + overlay (name/starred/archived), or null if it has no
    transcript yet. Powers the in-overlay rename/star/archive actions. `mode` is the
    locked surface (chat/terminal), surfaced top-level too so a ?chat= deep link can
    restore the right one even before any transcript exists. `agent` is claude|grok|codex.

    `id` is the loom chat id the sidebar knows this chat by: a link may carry the native session id
    of a chat whose conversation came out under another id (sessions.bind_session), and a chat with
    no transcript under its own id is searched for one (sessions.repair_binding) — so an old link
    lands in the real conversation instead of an empty chat."""
    sid = sessions.canonical_id(sid)
    chat = sessions.get_chat(sid)
    if chat is None and sessions.repair_binding(sid):
        chat = sessions.get_chat(sid)
    ov = sessions.get_overlay(sid)
    mode = ov.get("mode")
    agent = agents.normalize_agent(ov.get("agent"))
    if chat is not None:
        chat = {**chat, "mode": mode, "agent": agent}
    # `cwd` top-level too: a chat with no transcript yet has no `chat` row, but its task worktree
    # is still where it must open.
    # `archived` top-level too: the raw index row has no overlay flags, and the chat header offers "unarchive" for an archived chat that's open.
    return {"id": sid, "chat": chat, "mode": mode, "agent": agent, "cwd": _chat_cwd(sid), "archived": bool(ov.get("archived"))}


def _chat_default_repo(chat: dict) -> str | None:
    """The "owner/repo" a bare PR number in this chat refers to."""
    if chat.get("pr_repo"):
        return chat["pr_repo"]
    for key in chat.get("pr_seen") or {}:
        return key.rpartition("#")[0]
    return github.repo_for_dir(chat.get("cwd"))


def _pinned_keys(ov: dict, chat: dict) -> list[str]:
    keys = list(ov.get("prs_pinned") or [])
    if ov.get("pr"):  # legacy single manual PR (bare number)
        repo = _chat_default_repo(chat)
        if repo:
            keys.append(f"{repo}#{int(ov['pr'])}")
    return keys


@router.get("/chats/{sid}/prs")
def chat_prs(sid: str) -> dict:
    """The chat's branch + its PRs enriched with live GitHub status (via `gh`, cached).

    PRs = the ones this chat CREATED (github.created_prs over the transcript evidence; a
    pasted/looked-up old PR never qualifies) + any the user pinned, minus any they removed.
    `source` on each is "created" | "scouted" (found by the PR scout, D29) | "pinned"."""
    chat = sessions.get_chat(sid) or {}
    ov = sessions.get_overlay(sid)
    hidden = set(ov.get("prs_hidden") or [])
    keys = [(k, "created") for k in github.created_prs(chat.get("pr_seen") or {}, chat.get("tool_windows") or [])]
    keys += [(k, "scouted") for k in ov.get("prs_scouted") or []]
    keys += [(k, "pinned") for k in _pinned_keys(ov, chat)]
    out, done = [], set()
    for key, source in keys:
        if key in done or key in hidden:
            continue
        done.add(key)
        repo, _, n = key.rpartition("#")
        out.append({**github.pr_status(repo, int(n)), "source": source})
    return {"branch": chat.get("branch"), "prs": out}


@router.get("/prs/status")
async def prs_status(
    ref: list[str] = Query(default=[]), chat: str | None = None, x_loom_chat: str | None = Header(None),
) -> dict:
    """The GitHub status of PRs, from loom's own (cached) sync — what `loom pr status` prints, so an agent needn't run `gh pr view|checks|status` (D40).
    `ref`s (URL / owner/repo#n / n) if given, else the PRs of `chat` (default: the caller's chat — X-Loom-Chat). Each carries `text`, a one-line summary."""
    cid = sessions.canonical_id(chat or x_loom_chat) if (chat or x_loom_chat) else None
    default_repo = None
    if cid:
        default_repo = _chat_default_repo(sessions.get_chat(cid) or {})
    return {"chat": cid, "prs": await run_in_threadpool(prnote.live_statuses, cid, ref or None, default_repo)}


class FindPrIn(BaseModel):
    query: str
    history: list[str] = []  # refinements typed after the first description
    days: int | None = None  # look this far back (default: what the description implies, else 45 days)
    project: str | None = None  # limit to one project


@router.post("/find-pr")
def find_pr_start(body: FindPrIn) -> dict:
    """Find a PR (and the chat that wrote it) from a loose description — a background job; poll /find-pr/{job}. D31."""
    if not body.query.strip():
        raise HTTPException(400, "describe the PR you're looking for")
    return {"job": findpr.start(body.query, body.history, body.days, body.project)}


@router.get("/find-pr/{job}")
def find_pr_poll(job: str) -> dict:
    j = findpr.get(job)
    if j is None:
        raise HTTPException(404, "unknown or expired search")
    return {"phase": j["phase"], "done": j["done"], "error": j["error"], "result": j["result"]}


# --- artifacts (D34) --------------------------------------------------------------------------------
class ArtifactIn(BaseModel):
    ref: str  # a file path (relative → the chat's worktree) or a URL
    title: str = ""
    description: str = ""
    kind: str = ""


_artifact_scanned: dict[str, float] = {}


def _chat_row(sid: str) -> dict | None:
    """Just what a transcript scan needs, without listing every chat."""
    ov = sessions.get_overlay(sid) or {}
    p = sessions._find_transcript(sid)
    return {"id": sid, "agent": ov.get("agent") or "claude", "cwd": _chat_cwd(sid), "size": p.stat().st_size if p and p.exists() else 0,
            "last_active": p.stat().st_mtime if p and p.exists() else 0}


@router.get("/chats/{sid}/artifacts")
async def chat_artifacts(sid: str, scan: bool = False) -> dict:
    """The artifacts logged for a chat, newest first. `scan=true` first looks for new ones in its transcript (incremental, throttled)."""
    sid = sessions.canonical_id(sid)
    if scan and time.monotonic() - _artifact_scanned.get(sid, 0) > 8:
        _artifact_scanned[sid] = time.monotonic()
        chat = await run_in_threadpool(_chat_row, sid)
        if chat:
            await run_in_threadpool(artifacts.scan_chat, chat)
    return {"artifacts": await run_in_threadpool(artifacts.list_chat, sid)}


@router.post("/chats/{sid}/artifacts")
async def add_chat_artifact(sid: str, body: ArtifactIn, x_loom_chat: str | None = Header(None)) -> dict:
    """Log an artifact against a chat: from an agent (`loom artifact add`, which carries X-Loom-Chat) or from the dashboard."""
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    try:
        return await run_in_threadpool(lambda: artifacts.add(sid, body.ref, title=body.title, description=body.description, kind=body.kind,
                                                             source="agent" if x_loom_chat else "user", cwd=_chat_cwd(sid)))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _with_chat(rows: list[dict]) -> list[dict]:
    chats = {c["id"]: c for c in sessions.list_chats(scope="all", tab="all")}
    out = []
    for r in rows:
        c = chats.get(r["chat_id"]) or {}
        out.append({**r, "chat_name": c.get("name") or c.get("display_title") or r["chat_id"][:8], "repo": c.get("repo"), "archived": bool(c.get("archived")),
                    "cwd": c.get("cwd"), "agent": c.get("agent"), "mode": c.get("mode"), "chat_known": bool(c)})
    return out


@router.get("/artifacts")
async def list_artifacts(q: str = "", kind: str | None = None, chat: str | None = None, project: str | None = None, limit: int = 300) -> dict:
    """Every artifact, newest first — or the best matches for free text `q` — with the chat that made each. Filter by kind / chat / project."""
    rows = await run_in_threadpool(lambda: artifacts.search(q, kind=kind, limit=1000))
    if chat:
        cid = sessions.canonical_id(chat)
        rows = [r for r in rows if r["chat_id"] == cid]
    out = await run_in_threadpool(_with_chat, rows)
    if project:
        out = [r for r in out if r["repo"] == project]
    return {"artifacts": out[:limit], "stats": artifacts.stats(), "counts": artifacts.counts()}


@router.delete("/artifacts/{artifact_id}")
async def delete_artifact(artifact_id: int) -> dict:
    if not await run_in_threadpool(artifacts.remove, artifact_id):
        raise HTTPException(404, "no such artifact")
    return {"ok": True}


_INLINE_TEXT = {".md": "text/plain", ".json": "text/plain", ".csv": "text/plain", ".txt": "text/plain"}


@router.get("/artifacts/{artifact_id}/file")
async def artifact_file(artifact_id: int, download: bool = False):
    """A file artifact's stored copy. Served only by id from ~/.loom/artifacts/ (never an arbitrary path) and sandboxed — an agent-written HTML page
    can run its scripts but gets an opaque origin, so it can't touch loom's API."""
    a = await run_in_threadpool(artifacts.get, artifact_id)
    if not a or a["hidden"] or a["ref_type"] != "file" or not a["stored"] or not Path(a["stored"]).is_file():
        raise HTTPException(404, "no stored copy of that artifact")
    p = Path(a["stored"])
    if artifacts.STORE.resolve() not in p.resolve().parents:
        raise HTTPException(404, "no stored copy of that artifact")
    ext = p.suffix.lower()
    media = _INLINE_TEXT.get(ext) or mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    headers = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
    if ext in (".html", ".htm", ".svg", ".xml"):
        headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups allow-forms allow-downloads"
    inline = ext in (".html", ".htm", ".svg", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp") or ext in _INLINE_TEXT
    headers["Content-Disposition"] = f'{"inline" if inline and not download else "attachment"}; filename="{p.name}"'
    return FileResponse(p, media_type=media, headers=headers)


@router.post("/artifacts/{artifact_id}/open")
async def open_artifact(artifact_id: int, reveal: bool = False) -> dict:
    """Open the file with the machine's default app (or reveal it in Finder). macOS/Linux; the dashboard is on this machine."""
    a = await run_in_threadpool(artifacts.get, artifact_id)
    if not a or a["hidden"] or a["ref_type"] != "file":
        raise HTTPException(404, "no such file artifact")
    target = a["ref"] if Path(a["ref"]).exists() else a["stored"]
    if not target or not Path(target).exists():
        raise HTTPException(404, "the file is gone and no copy was kept")
    if not reveal and not artifacts.openable(target):
        raise HTTPException(400, "loom only opens document-like files (html, pdf, office, images…) — use reveal to find this one in Finder")
    cmd = (["open", "-R", target] if reveal else ["open", target]) if sys.platform == "darwin" else ["xdg-open", str(Path(target).parent if reveal else target)]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
    return {"ok": True, "path": target}


@router.get("/index/status")
def index_status() -> dict:
    """The background session index (core/sessindex.py): how far along it is, today's Haiku usage, paused?"""
    return sessindex.status()


@router.post("/index/pause")
def index_pause() -> dict:
    sessindex.set_paused(True)
    return sessindex.status()


@router.post("/index/resume")
def index_resume() -> dict:
    sessindex.set_paused(False)
    return sessindex.status()


class IndexRunIn(BaseModel):
    chat_id: str | None = None  # one chat now (facts + a Haiku summary), regardless of how recently it was active
    haiku: bool = True


@router.post("/index/run")
async def index_run(body: IndexRunIn) -> dict:
    """Index one session immediately — useful right after a session ends, or to test the summary. Without `chat_id`, runs one pass of the worker."""
    if not body.chat_id:
        return {"did": await run_in_threadpool(sessindex.tick)}
    sid = sessions.canonical_id(body.chat_id)
    chat = await run_in_threadpool(lambda: next((c for c in sessions.list_chats(scope="all", tab="all") if c["id"] == sid), None))
    if not chat:
        raise HTTPException(404, f"unknown chat '{body.chat_id}'")
    return await run_in_threadpool(sessindex.index_now, chat, haiku=body.haiku)


@router.get("/prs/chats")
def chats_for_pr(ref: str, cwd: str | None = None, x_loom_chat: str | None = Header(None)) -> dict:
    """Which loom chats are tied to this PR (created it / user-pinned it / its branch is the PR's head)?
    `ref`: a PR URL, owner/repo#N, or a bare number — resolved against the calling chat's repo (or `cwd`'s)."""
    default_repo = None
    if x_loom_chat:
        me = sessions.canonical_id(x_loom_chat)
        default_repo = _chat_default_repo(sessions.get_chat(me) or {}) or github.repo_for_dir(_chat_cwd(me))
    default_repo = default_repo or github.repo_for_dir(cwd)
    try:
        repo, number = github.parse_pr_ref(ref, default_repo)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return prlink.chats_for_pr(repo, number)


@router.post("/chats/{sid}/pr-scout")
async def pr_scout(sid: str, force: bool = False) -> dict:
    """One PR-scout pass over this chat (the dashboard calls it every minute while the chat is open):
    finds PRs the transcript scraper missed and links them. Throttled server-side; see core/prscout.py."""
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    return await run_in_threadpool(lambda: prscout.scan(sid, force=force))


class PrRefIn(BaseModel):
    ref: str  # a PR URL, "#123", or "123" (→ the chat's repo)


@router.post("/chats/{sid}/prs")
def pin_chat_pr(sid: str, body: PrRefIn) -> dict:
    """Pin a PR to the chat (for one it didn't create, e.g. picked up from elsewhere)."""
    ref = body.ref.strip()
    m = re.search(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)", ref)
    if m:
        key = f"{m.group(1)}#{int(m.group(2))}"
    elif re.fullmatch(r"#?\d+", ref):
        repo = _chat_default_repo(sessions.get_chat(sid) or {})
        if not repo:
            raise HTTPException(400, "can't tell which repo — paste the full PR URL")
        key = f"{repo}#{int(ref.lstrip('#'))}"
    else:
        raise HTTPException(400, "expected a PR URL or number")
    ov = sessions.get_overlay(sid)
    pinned = [k for k in ov.get("prs_pinned") or [] if k != key] + [key]
    hidden = [k for k in ov.get("prs_hidden") or [] if k != key]
    sessions.set_overlay(sid, {"prs_pinned": pinned, "prs_hidden": hidden})
    return {"key": key}


@router.delete("/chats/{sid}/prs")
def remove_chat_pr(sid: str, repo: str, number: int) -> dict:
    """Remove a PR chip: unpin it, and hide it if the chat would otherwise detect it."""
    key = f"{repo}#{number}"
    ov = sessions.get_overlay(sid)
    patch: dict = {
        "prs_pinned": [k for k in ov.get("prs_pinned") or [] if k != key],
        "prs_hidden": sorted(set(ov.get("prs_hidden") or []) | {key}),
    }
    chat = sessions.get_chat(sid) or {}
    if ov.get("pr") and _pinned_keys({"pr": ov["pr"]}, chat) == [key]:
        patch["pr"] = None
    sessions.set_overlay(sid, patch)
    return {"ok": True}


@router.get("/chats/{sid}/brief")
def chat_brief(sid: str, auto: bool = False) -> dict:
    """The chat's status brief (cached; see core/briefs.py). `auto` = the status panel is
    open: regenerate in the background when one is due, so only watched chats spend tokens."""
    if auto:
        briefs.refresh(sid)
    return briefs.get(sid)


@router.post("/chats/{sid}/brief")
def refresh_chat_brief(sid: str) -> dict:
    """Regenerate the brief now (the panel's ↻)."""
    briefs.refresh(sid, force=True)
    return briefs.get(sid)


class OpenIdeIn(BaseModel):
    cwd: str


def _editor_command(cwd: str) -> str:
    """The editor-open command template for this cwd. Resolution order: `$LOOM_EDITOR`
    (per-machine override) → the cwd's repo `.loom.yaml` `editor:` → the cursor default.
    A full command template; `{worktree}` is substituted before running (e.g.
    "cursor --new-window {worktree}", "code --new-window {worktree}", "subl {worktree}")."""
    env = os.environ.get("LOOM_EDITOR")
    if env:
        return env
    target = Path(cwd).expanduser().resolve()
    for t in registry.list_tasks():
        if not t.worktree_path:
            continue
        wt = Path(t.worktree_path).expanduser().resolve()
        if target == wt or wt in target.parents:
            with contextlib.suppress(Exception):
                return load_repo_config(t.repo_root).editor
            break
    return "cursor --new-window {worktree}"


# macOS app-bundle fallbacks for editors whose CLI often isn't on PATH (you have the .app but
# never ran "install '<cli>' command in PATH"). cli -> .app name; the bin lives at
# <app>/Contents/Resources/app/bin/<cli> (the VS Code-derived family: Cursor, VS Code, …).
_EDITOR_APPS = {"cursor": "Cursor", "code": "Visual Studio Code", "codium": "VSCodium", "windsurf": "Windsurf"}


def _resolve_cli(cli: str) -> str | None:
    """Absolute path to an editor CLI: prefer PATH, else look inside the known .app bundle."""
    found = shutil.which(cli)
    if found:
        return found
    app = _EDITOR_APPS.get(cli)
    if app:
        for base in ("/Applications", str(Path.home() / "Applications")):
            p = Path(base) / f"{app}.app/Contents/Resources/app/bin/{cli}"
            if p.exists():
                return str(p)
    return None


@router.post("/ide")
def open_ide(body: OpenIdeIn) -> dict:
    """Open a worktree folder in the configured editor (the chat header's edit button).
    The command comes from `$LOOM_EDITOR` or the repo's `.loom.yaml` `editor:` field, so
    Cursor / VS Code / Sublime / etc. all work without hardcoding any one of them."""
    p = Path(body.cwd).expanduser()
    if not p.is_dir():
        raise HTTPException(400, f"no such directory: {body.cwd}")
    template = _editor_command(body.cwd)
    parts = shlex.split(template)
    if not parts:
        raise HTTPException(400, "empty editor command — set `editor:` in .loom.yaml or $LOOM_EDITOR")
    # Resolve the CLI (PATH or .app bundle) so it works even when the shell command isn't installed.
    cli = _resolve_cli(parts[0])
    if not cli:
        raise HTTPException(
            400,
            f"editor '{parts[0]}' not found — install its CLI on PATH (e.g. Cursor → "
            "“Shell Command: Install 'cursor' command in PATH”), or set `editor:` / $LOOM_EDITOR",
        )
    # Substitute the worktree path into the args (not the CLI); split-then-substitute keeps a path
    # with spaces as one argv entry. A bare command (no {worktree}) gets the path appended.
    argv = [cli] + [os.path.expandvars(a.replace("{worktree}", str(p))) for a in parts[1:]]
    if "{worktree}" not in template:
        argv.append(str(p))
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"could not run editor command ({template!r}): {e}") from e
    if r.returncode != 0:
        raise HTTPException(400, (r.stderr or r.stdout or f"editor command failed: {template!r}").strip())
    return {"opened": True}


class ShellIn(BaseModel):
    cwd: str


@router.post("/shell")
def open_shell(body: ShellIn) -> dict:
    """Open a plain native shell (Terminal.app) at a directory — e.g. a worktree — WITHOUT
    claude. The launcher drops the one-shot skip-autoclaude marker so a guarded ~/.zshrc won't
    auto-start claude in the new window. For quick git/file pokes alongside the running agent."""
    p = Path(body.cwd).expanduser()
    if not p.is_dir():
        raise HTTPException(400, f"no such directory: {body.cwd}")
    opened = claude_session._launch(f"cd {shlex.quote(str(p))}", label=p.name, prefer="terminal")
    return {"opened": opened}


@router.get("/pr-branches")
async def pr_branches(cwd: str, scope: str = "mine") -> dict:
    """The repo's open PRs (yours, or `scope=all`), each with the local worktree already on its branch — the `⧉ terminal` picker (D37)."""
    try:
        return await run_in_threadpool(prbranches.list_open, cwd, scope != "all")
    except prbranches.PrBranchError as e:
        raise HTTPException(400, str(e)) from e


class PrOpenIn(BaseModel):
    cwd: str  # a directory of the repo (the chat's worktree)
    number: int
    branch: str
    cross_repo: bool = False


@router.post("/pr-branches/open")
async def open_pr_branch(body: PrOpenIn) -> dict:
    """Open a native shell on an open PR's branch: in the worktree that already has it, else in a new worktree (D37)."""
    try:
        res = await run_in_threadpool(prbranches.open_branch, body.cwd, body.number, body.branch, body.cross_repo)
    except prbranches.PrBranchError as e:
        raise HTTPException(400, str(e)) from e
    opened = claude_session._launch(f"cd {shlex.quote(res['path'])}", label=Path(res["path"]).name, prefer="terminal")
    return {**res, "opened": opened}


@router.get("/terminals")
def list_terminals(detached: bool = False) -> dict:
    """Live terminal sessions + how long each has been idle — drives the sidebar's
    working-pulse / 'needs you' indicators. `detached` also lists running agents loom hasn't
    re-attached since a restart (the `loom` CLI's status column)."""
    return {"terminals": terminals.list_active(detached=detached)}


@router.get("/recovery")
def list_recovery() -> dict:
    """Every chat that is stopped on an API error / crash loom is retrying, gave up on, or won't retry (core/recovery.py, D45) — what the
    sidebar's chips show. A separate list from /terminals: a crashed agent has no terminal row while loom is restarting it."""
    return {"recovery": recovery.snapshot()}


@router.get("/chats/{sid}/recovery")
def get_recovery(sid: str) -> dict:
    """Is this chat stopped on an API error (or a crash) that loom is retrying / has given up on? null when not."""
    return {"recovery": recovery.public(sessions.canonical_id(sid))}


@router.post("/chats/{sid}/recovery/retry")
async def retry_recovery(sid: str) -> dict:
    """"Retry now": nudge the chat's agent to continue, whatever the backoff schedule says."""
    sid = sessions.canonical_id(sid)
    try:
        out = await recovery.retry_now(sid)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except terminals.ComposerBusy as e:
        raise HTTPException(409, str(e)) from e
    return {"result": out, "recovery": recovery.public(sid)}


@router.post("/chats/{sid}/recovery/stop")
def stop_recovery(sid: str) -> dict:
    """Stop retrying this chat's current API error (and dismiss its alert)."""
    sid = sessions.canonical_id(sid)
    recovery.stop(sid)
    return {"recovery": recovery.public(sid)}


class UploadIn(BaseModel):
    data: str  # base64-encoded file bytes
    name: str | None = None


@router.post("/terminals/{chat_id}/upload")
async def terminal_upload(chat_id: str, body: UploadIn) -> dict:
    """Drop a file (image, PDF, CSV, …) into a terminal chat: save it server-side and type its
    path into claude's input — the same mechanism as dragging a file into a native terminal
    (claude reads it from the path). Runs in the event loop (async) so the PTY write is on the
    loop thread."""
    ts = terminals.get(chat_id)
    if ts is None:
        raise HTTPException(404, "no live terminal session for this chat")
    # Preserve the original extension (sanitized) so claude reads it as the right type; drop it
    # if the name has no clean short alphanumeric extension.
    ext = os.path.splitext(body.name or "")[1].lower()
    if not (1 < len(ext) <= 8 and ext.startswith(".") and ext[1:].isalnum()):
        ext = ""
    updir = LOOM_HOME / "uploads"
    updir.mkdir(parents=True, exist_ok=True)
    path = updir / f"{uuid.uuid4().hex}{ext}"
    try:
        path.write_bytes(base64.b64decode(body.data))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"bad file data: {e}") from e
    ts.write((str(path) + " ").encode())  # insert the path at claude's cursor, like a native drag
    return {"path": str(path)}


@router.websocket("/ws/term")
async def term_ws(websocket: WebSocket) -> None:
    """Terminal mode: bridge a hosted agent PTY (the pty daemon) to xterm.js as raw bytes.

    Browser → server: JSON `{type:"input"|"resize"|"ping", ...}`.
    Server → browser: binary frames = terminal output; JSON frames = control (exit/pong).
    """
    await websocket.accept()
    try:
        start = await websocket.receive_json()
    except Exception:  # noqa: BLE001
        return
    chat_id = start.get("chat_id") or start.get("resume")
    if not chat_id:
        with contextlib.suppress(Exception):
            await websocket.close()
        return
    chat_id = sessions.canonical_id(chat_id)  # an old link's session id → the loom chat id that owns the terminal
    # The browser's cwd, else where the chat's task lives. A `?chat=` deep link to a chat with no
    # transcript yet (a fresh task) has no cwd to send — without this fallback the agent would
    # launch in $HOME, sit at claude's folder-trust prompt, and never reach the worktree.
    cwd = start.get("cwd") or _chat_cwd(chat_id)
    # A tab left open on an archived chat (its agent stopped by the archive) auto-reconnects after
    # a loom restart / network blip — that must not quietly relaunch the agent the archive stopped.
    # Explicit opens (first attach) still resume it. Keep the socket open but idle (answering pings)
    # so the client shows "exited" instead of looping on reconnects.
    if start.get("reconnect") and sessions.get_overlay(chat_id).get("archived"):
        loop = asyncio.get_running_loop()
        if not await loop.run_in_executor(None, terminals.process_alive, chat_id):
            with contextlib.suppress(Exception):
                await websocket.send_json({"type": "exit"})
                while True:
                    if (await websocket.receive_json()).get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
            return
    # Floor the initial session size: a first frame from a zero-size / collapsed pane would create
    # the session (and launch the agent) at a few columns and permanently mis-wrap the TUI.
    cols = max(int(start.get("cols") or 120), 20)
    rows = max(int(start.get("rows") or 32), 5)
    # Lock terminal mode; set agent only if not already locked (create-time wins).
    # Prefer client → index-derived agent → claude default so external grok/codex
    # transcripts still open under their own CLI when the overlay hasn't been written yet.
    with contextlib.suppress(Exception):
        ov = sessions.get_overlay(chat_id)
        patch: dict = {"mode": "terminal"}
        if not ov.get("agent"):
            indexed = None
            with contextlib.suppress(Exception):
                chat = sessions.get_chat(chat_id)
                if chat:
                    indexed = chat.get("agent")
            patch["agent"] = agents.normalize_agent(start.get("agent") or indexed)
        sessions.set_overlay(chat_id, patch)
    agent = agents.normalize_agent(sessions.get_overlay(chat_id).get("agent"))
    try:
        ts = await terminals.open_terminal(chat_id, cwd, cols, rows)
    except Exception as e:  # noqa: BLE001 — surface a launch failure to the client
        with contextlib.suppress(Exception):
            await websocket.send_json({"type": "error", "message": str(e)})
            await websocket.close()
        return
    perf.log(f"WS open {chat_id} agent={agent} backend={ts.backend} subs={len(ts.subscribers) + 1}")
    # Tell the client which host + agent backs this session BEFORE any output: it branches the
    # wheel path (tmux = forward SGR wheel; pty = scroll xterm's own scrollback).
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "backend", "backend": ts.backend, "agent": agent})
    await ts.subscribe(websocket)  # repaint/snapshot for the newcomer
    try:
        while True:
            m = await websocket.receive_json()
            t = m.get("type")
            if t == "input":
                ts.write((m.get("data") or "").encode())
            elif t == "resize":
                ts.resize(int(m.get("cols") or cols), int(m.get("rows") or rows))
            elif t == "repaint":
                perf.log(f"WS repaint {chat_id}")  # full redraw — a burst here == flicker on typing
                await ts.repaint()  # tmux: refresh-client redraw; pty: settled snapshot bracket
            elif t == "reload":
                # Restart the agent in place at the browser's size (the "↻ restart" button) — see terminals.reload_terminal.
                perf.log(f"WS reload {chat_id} force={bool(m.get('force'))}")
                new_ts, blockers = await terminals.reload_terminal(
                    chat_id, cwd, max(int(m.get("cols") or cols), 20), max(int(m.get("rows") or rows), 5), force=bool(m.get("force")))
                if blockers:
                    await websocket.send_json({"type": "reload-blocked", **blockers})
                elif new_ts is not None and new_ts is not ts:
                    # The agent had exited, so a fresh session object now hosts it: follow it.
                    ts.unsubscribe(websocket)
                    ts = new_ts
                    with contextlib.suppress(Exception):
                        await websocket.send_json({"type": "reloading"})
                        await websocket.send_json({"type": "backend", "backend": ts.backend, "agent": agent})
                    await ts.subscribe(websocket)
            elif t == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except RuntimeError:
        # An abnormal close (browser reload / dropped socket) can surface as receive_json()
        # raising "WebSocket is not connected" instead of WebSocketDisconnect — same meaning
        # (the client is gone), so treat it as a normal disconnect rather than a 500.
        pass
    finally:
        ts.unsubscribe(websocket)
        perf.log(f"WS close {chat_id} subs={len(ts.subscribers)}")
