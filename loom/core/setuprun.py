"""A worktree's `.loom.yaml` `setup:` commands — run safely, and off the critical path (D42).

`setup:` is loom's generic per-worktree hook (link node_modules, `yarn install`, `uv sync`, codegen, …). It used to run inline in `create_task`:
no timeout, output discarded, exit code ignored — a slow install held the chat on "creating…" for minutes with nothing saying why, a hung one held it
forever, a failed one was silent. Now:

  - one thread runs the commands in order, each with a timeout (`setup_timeout`, default 45 min — installs really do take 20+), output teed to
    `~/.loom/logs/<task>-setup.log` (the log viewer's `setup` stream), a failed command is recorded and the rest still run (as before);
  - `create_task` waits at most `GRACE_S` for it (or all of it with `setup_blocking: true`): a fast setup finishes inside the window and nothing
    changes; a slow one lets the chat open while it carries on;
  - the status lives in `~/.loom/setup/<task>.json` — NOT in the task registry (whose writers read-modify-write whole tasks, so a concurrent
    upsert could un-finish it) — and carries a heartbeat, so a loom restart or crash can never leave it "running" forever (`interrupted`);
  - whatever needs a finished install waits on / is told about it (`SetupRunning`, `wait_done`, core/setupnote.py).

Status values: running | done | failed | timeout | interrupted. A repo with no `setup:` has no status at all (`status()` is None).
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import time

from loom.core.config import LOGS_DIR, LOOM_HOME, ensure_dirs

GRACE_S = 10.0        # create_task waits this long for setup before letting the chat open (setup_blocking: true waits for all of it)
HEARTBEAT_S = 10.0    # the running thread re-stamps its status this often …
STALE_S = 45.0        # … so a "running" nobody has touched for this long belongs to a dead loom
KILL_GRACE_S = 10.0   # SIGTERM → SIGKILL on a timed-out / cancelled command

STATE_DIR = LOOM_HOME / "setup"

_lock = threading.Lock()
_threads: dict[str, threading.Thread] = {}
_procs: dict[str, subprocess.Popen] = {}
_cancelled: set[str] = set()
_cache: dict[str, tuple[tuple[float, int], dict]] = {}


class SetupRunning(RuntimeError):
    """Raised by things that need a finished install (starting the dev stack) while setup is still running. The message is shown as-is."""


# --- files ------------------------------------------------------------------------------------------
def _short(cmd: str, n: int = 60) -> str:
    cmd = " ".join(cmd.split())
    return cmd if len(cmd) <= n else cmd[: n - 1] + "…"


def log_path(task_id: str) -> str:
    return str(LOGS_DIR / f"{task_id}-setup.log")


def _state_path(task_id: str):
    return STATE_DIR / f"{task_id}.json"


def _save(task_id: str, st: dict) -> None:
    with _lock:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(STATE_DIR), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(st, f)
            os.replace(tmp, _state_path(task_id))  # atomic: a reader never sees half a file
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        _cache.pop(task_id, None)


def _load(task_id: str) -> dict | None:
    p = _state_path(task_id)
    try:
        s = p.stat()
    except OSError:
        return None
    key = (s.st_mtime, s.st_size)
    hit = _cache.get(task_id)
    if hit and hit[0] == key:
        return dict(hit[1])
    try:
        st = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    _cache[task_id] = (key, st)
    return dict(st)


def _update(task_id: str, **kw) -> dict | None:
    st = _load(task_id)
    if st is None:
        return None
    st.update(kw, heartbeat=time.time())
    _save(task_id, st)
    return st


# --- reading status ------------------------------------------------------------------------------------
def _owner_dead(pid: int | None) -> bool:
    if not pid:
        return True
    if pid == os.getpid():
        return True  # it's us, but there is no live thread for it (see status()) — the thread died
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False  # alive, just not ours to signal
    return False


def status(task_id: str) -> dict | None:
    """The task's setup status (None if its repo has no `setup:`), plus `elapsed_s`. A `running` status whose runner is gone — loom restarted or
    crashed, the thread died — is turned into `interrupted` right here, so nothing is ever stuck "installing…"."""
    st = _load(task_id)
    if st is None:
        return None
    if st.get("status") == "running":
        t = _threads.get(task_id)
        if not (t and t.is_alive()):
            stale = time.time() - float(st.get("heartbeat") or 0) > STALE_S
            if stale or _owner_dead(st.get("owner_pid")):
                st = _finish(task_id, "interrupted", message="loom restarted (or crashed) while setup was running — re-run it", only_if_running=True) or st
    end = st.get("finished_at") or time.time()
    st["elapsed_s"] = max(0.0, end - float(st.get("started_at") or end))
    return st


def is_running(task_id: str) -> bool:
    st = status(task_id)
    return bool(st and st.get("status") == "running")


def describe(st: dict) -> str:
    """One line for humans / agents: "running — step 2/3 `yarn install`, 41 s" · "failed — step 2/3 `cmd` exited 1" · "done"."""
    s = st.get("status")
    cmd = (st.get("command") or "").strip()
    cmd = cmd if len(cmd) <= 70 else cmd[:67] + "…"
    where = f"step {st.get('step')}/{st.get('total')} `{cmd}`" if cmd else ""
    el = int(st.get("elapsed_s") or 0)
    if s == "running":
        return f"running — {where}, {el} s so far" if where else f"running, {el} s so far"
    if s == "done":
        return f"done in {el} s"
    return f"{s} — {st.get('message') or where}".rstrip(" —")


def wait_done(task_id: str, ceiling_s: float) -> dict | None:
    """Block until setup is no longer running (or `ceiling_s` passes); returns the status then. For work that must not run on a half-installed tree."""
    end = time.monotonic() + ceiling_s
    while True:
        st = status(task_id)
        if not st or st.get("status") != "running" or time.monotonic() >= end:
            return st
        time.sleep(0.5)


def require_ready(task_id: str) -> None:
    """Raise SetupRunning (with the log path) if setup is still running."""
    st = status(task_id)
    if st and st.get("status") == "running":
        raise SetupRunning(
            f"dependencies are still being set up ({describe(st)}) — starting now would run against a half-installed tree. "
            f"Wait for it to finish, or read the log: {st.get('log_path') or log_path(task_id)}"
        )


# --- running -------------------------------------------------------------------------------------------
def _finish(task_id: str, status_: str, *, message: str | None = None, only_if_running: bool = False, **kw) -> dict | None:
    cur = _load(task_id)
    if cur is None or (only_if_running and cur.get("status") != "running"):
        return cur
    cur.update(kw, status=status_, finished_at=time.time(), heartbeat=time.time())
    if message is not None:
        cur["message"] = message
    _save(task_id, cur)
    return cur


def _kill_group(p: subprocess.Popen, sig: int) -> None:
    """Signal a command we spawned (its own session → its own process group, so npm/yarn workers go too). We hold the Popen, so the PID can't have been recycled."""
    if p.poll() is not None:
        return
    try:
        os.killpg(p.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    except OSError:
        with contextlib.suppress(OSError):
            p.send_signal(sig)


def _stop(p: subprocess.Popen) -> None:
    _kill_group(p, signal.SIGTERM)
    try:
        p.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        _kill_group(p, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=5)


def _wait_cmd(task_id: str, p: subprocess.Popen, timeout_s: float) -> int | str:
    """The command's exit code, or "timeout" / "cancelled". Re-stamps the heartbeat while it waits."""
    deadline = time.monotonic() + timeout_s
    while True:
        if task_id in _cancelled:
            _stop(p)
            return "cancelled"
        left = deadline - time.monotonic()
        if left <= 0:
            _stop(p)
            return "timeout"
        try:
            return p.wait(timeout=min(HEARTBEAT_S, left))
        except subprocess.TimeoutExpired:
            _update(task_id)


def _run(task_id: str, cwd: str, commands: list[str], timeout_s: float) -> None:
    failed: list[tuple[int, str, int]] = []
    final = "done"
    message: str | None = None
    try:
        ensure_dirs()
        with open(log_path(task_id), "wb", buffering=0) as logf:
            for i, cmd in enumerate(commands, 1):
                if task_id in _cancelled:
                    final, message = "interrupted", "cancelled"
                    break
                _update(task_id, step=i, command=cmd)
                logf.write(f"\n$ {cmd}\n".encode())
                t0 = time.monotonic()
                try:
                    p = subprocess.Popen(
                        cmd, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as e:
                    logf.write(f"[could not start: {e}]\n".encode())
                    failed.append((i, cmd, 127))
                    continue
                _procs[task_id] = p
                rc = _wait_cmd(task_id, p, timeout_s)
                _procs.pop(task_id, None)
                took = time.monotonic() - t0
                if rc == "timeout":
                    logf.write(f"\n[loom: killed after {timeout_s:.0f} s (setup_timeout) — a shared install/cache this script manages may need a check]\n".encode())
                    final = "timeout"
                    message = f"step {i}/{len(commands)} `{_short(cmd)}` timed out after {int(timeout_s)} s and was killed (setup_timeout)"
                    break
                if rc == "cancelled":
                    logf.write(b"\n[loom: cancelled]\n")
                    final, message = "interrupted", "cancelled"
                    break
                logf.write(f"[exit {rc} in {took:.1f}s]\n".encode())
                if rc != 0:
                    failed.append((i, cmd, int(rc)))
        if final == "done" and failed:
            final = "failed"
            i, cmd, rc = failed[0]
            more = f" (+{len(failed) - 1} more failed)" if len(failed) > 1 else ""
            message = f"step {i}/{len(commands)} `{_short(cmd)}` exited {rc}{more}"
    except Exception as e:  # noqa: BLE001 — the runner must always leave a final status
        final, message = "failed", f"setup runner error: {e}"
    finally:
        _procs.pop(task_id, None)
        _finish(task_id, final, message=message, exit_code=(failed[0][2] if failed else (0 if final == "done" else None)), failed_steps=len(failed))
        _threads.pop(task_id, None)
        _cancelled.discard(task_id)


def start(task_id: str, cwd: str, commands: list[str], *, timeout_s: float, wait: float | None) -> dict | None:
    """Run `commands` (already rendered) in `cwd`, in a background thread; wait up to `wait` seconds for them (None = for all of them, each bounded
    by `timeout_s`). Returns the status then (still `running` if it outlived the wait). No commands → None, nothing recorded. Raises SetupRunning if
    it is already running for this task."""
    if not commands:
        return None
    t = _threads.get(task_id)
    if t and t.is_alive():
        raise SetupRunning("setup is already running for this task")
    now = time.time()
    _cancelled.discard(task_id)
    _save(task_id, {
        "task": task_id, "status": "running", "started_at": now, "finished_at": None, "heartbeat": now, "owner_pid": os.getpid(),
        "step": 0, "total": len(commands), "command": None, "exit_code": None, "message": None, "failed_steps": 0,
        "log_path": log_path(task_id), "timeout_s": timeout_s,
    })
    t = threading.Thread(target=_run, args=(task_id, cwd, list(commands), float(timeout_s)), name=f"setup-{task_id}", daemon=True)
    _threads[task_id] = t
    t.start()
    t.join(timeout=wait)
    return status(task_id)


# --- lifecycle ---------------------------------------------------------------------------------------------
def cancel(task_id: str, *, wait_s: float = 15.0) -> None:
    """Stop a running setup (its worktree is about to be deleted). Returns once it has stopped (or after `wait_s`)."""
    t = _threads.get(task_id)
    if not (t and t.is_alive()):
        return
    _cancelled.add(task_id)
    p = _procs.get(task_id)
    if p:
        _kill_group(p, signal.SIGTERM)
    t.join(timeout=wait_s)


def forget(task_id: str) -> None:
    """Drop a removed task's setup status and log."""
    cancel(task_id)
    with _lock:
        _cache.pop(task_id, None)
    for p in (_state_path(task_id), log_path(task_id)):
        with contextlib.suppress(OSError):
            os.unlink(p)


def recover() -> list[str]:
    """At server start: any `running` status whose runner is gone (the previous loom died) becomes `interrupted`. Returns those task ids."""
    out: list[str] = []
    if not STATE_DIR.is_dir():
        return out
    for p in STATE_DIR.glob("*.json"):
        tid = p.stem
        before = _load(tid)
        if before and before.get("status") == "running":
            after = status(tid)
            if after and after.get("status") == "interrupted":
                out.append(tid)
    return out
