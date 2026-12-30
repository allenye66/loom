"""The task registry (D53): every worktree task and its dev stack, in SQLite (`tasks`) instead of `registry.json`.

The old file was rewritten IN FULL (586 tasks, 327 KB) on every change by a read-modify-write: two writers changing different tasks at the same moment could lose one (a stale snapshot
of ALL tasks overwrote the other's change — how archived chats got port offsets back, D47), and "which task holds offset N" meant parsing everything. Now one change is one atomic row
write (`BEGIN IMMEDIATE`, across threads AND processes — the `loom` CLI writes tasks too), the important attributes are real columns (state, chat_id, the port offset, …) and the
running dev-stack processes are a JSON column.

What callers use is unchanged: `list_tasks()`, `get_task()`, `upsert()`, `update_many()`, `delete()` return / take the same `Task` models. New, for the places that used to read a task,
change it and write the whole thing back from a stale snapshot:

    update(task_id, fn)              apply `fn(task)` to the record AS IT IS NOW, atomically (return False from fn for "nothing to change")
    insert(task, allocate=fn)        create a task and give it a port offset in ONE transaction — `fn(taken_offsets) -> Ports` — so two chats created at the same instant (a lead
                                     spawning workers) can never be handed the same offset
    allocate_ports(task_id, fn)      the same for a task that has none (unarchive / first start)
    taken_offsets()                  offsets in use, straight from the database

Reads come from an in-process cache (the hot paths call `list_tasks()` per request); our own writes refresh it at once, another process's writes are noticed within `CHECK_EVERY_S` by the
change counter in `tasks_meta`, and `get_task` falls back to the database for an id it doesn't know yet.

The first touch imports an existing `registry.json` — in one transaction, once — and LEAVES THE FILE WHERE IT IS (see core/overlay.py for why: an older loom still running on the same
`~/.loom` must not find it gone). `export_json()` / `loom registry-export` is the way back.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from loom.core import db
from loom.core.config import REGISTRY_PATH
from loom.models import Task

LEGACY_PATH = REGISTRY_PATH
CHECK_EVERY_S = 1.0

_COLS = ("repo", "repo_root", "branch", "base_branch", "worktree_path", "state", "chat_id", "pr", "note", "port_offset", "port_backend", "port_frontend", "services", "created_at", "updated_at")
_UPSERT = (
    f"INSERT INTO tasks (id, {', '.join(_COLS)}) VALUES ({', '.join('?' * (len(_COLS) + 1))}) "
    f"ON CONFLICT(id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in _COLS)}"
)

_lock = threading.Lock()
_cache: dict[str, dict] | None = None
_cache_ver = -1
_checked_at = 0.0
_imported = False


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- row <-> the dict a Task is built from (the shape registry.json had) ------------------------------------------------------------------------------------
def _raw(row) -> dict:
    ports = {"offset": row["port_offset"], "backend": row["port_backend"], "frontend": row["port_frontend"]} if row["port_offset"] is not None else None
    try:
        services = json.loads(row["services"]) or []
    except (TypeError, ValueError):
        services = []
    return {
        "id": row["id"], "repo": row["repo"], "repo_root": row["repo_root"], "branch": row["branch"], "base_branch": row["base_branch"], "worktree_path": row["worktree_path"],
        "state": row["state"], "ports": ports, "services": services, "created_at": row["created_at"], "updated_at": row["updated_at"], "pr": row["pr"], "note": row["note"],
        "chat_id": row["chat_id"],
    }


def _params(task: Task) -> tuple:
    d = task.model_dump(mode="json")
    p = d["ports"] or {}
    return (
        d["id"], d["repo"], d["repo_root"], d["branch"], d["base_branch"], d["worktree_path"], d["state"], d["chat_id"], d["pr"], d["note"],
        p.get("offset"), p.get("backend"), p.get("frontend"), json.dumps(d["services"], separators=(",", ":")), d["created_at"], d["updated_at"],
    )


def _bump(con) -> int:
    con.execute("INSERT INTO tasks_meta (key, value) VALUES ('version', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
    return _version(con)


def _version(con) -> int:
    r = con.execute("SELECT value FROM tasks_meta WHERE key = 'version'").fetchone()
    return int(r["value"]) if r else 0


@contextlib.contextmanager
def _write():
    """One write transaction: yields (con, box); commits and bumps the change counter on success (unless the body set `box['noop']`), rolls back on any exception. `box['ver']` is the new version."""
    _import_legacy()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        box: dict = {}
        try:
            yield con, box
            if not box.get("noop"):
                box["ver"] = _bump(con)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise


def _refresh(box: dict, changed: dict[str, dict | None]) -> None:
    """Fold our own committed write into the cache at once (copy-on-write) — unless someone else wrote in between, in which case the next read reloads."""
    global _cache, _cache_ver, _checked_at
    ver = box.get("ver")
    with _lock:
        if _cache is not None and ver is not None and _cache_ver == ver - 1:
            nxt = dict(_cache)
            for tid, raw in changed.items():
                if raw is None:
                    nxt.pop(tid, None)
                else:
                    nxt[tid] = raw
            _cache, _cache_ver, _checked_at = nxt, ver, time.monotonic()
        else:
            _cache, _checked_at = None, 0.0


# --- the one-time import ---------------------------------------------------------------------------------------------------------------------------------------
def _import_legacy() -> None:
    global _imported
    if _imported:
        return
    with db.connect() as con:
        if not con.execute("SELECT value FROM tasks_meta WHERE key = 'imported'").fetchone():
            data: dict = {}
            if LEGACY_PATH.exists():
                with contextlib.suppress(OSError, ValueError):
                    loaded = json.loads(LEGACY_PATH.read_text())
                    data = loaded if isinstance(loaded, dict) else {}
            con.execute("BEGIN IMMEDIATE")
            try:
                if not con.execute("SELECT value FROM tasks_meta WHERE key = 'imported'").fetchone():  # another process may have won the race
                    n = skipped = 0
                    for tid, v in data.items():
                        try:
                            con.execute(_UPSERT, _params(Task(**v)))
                            n += 1
                        except Exception as e:  # noqa: BLE001 — one malformed entry must not stop the rest (or brick startup)
                            skipped += 1
                            print(f"[loom] registry import: skipped task {tid!r}: {str(e).splitlines()[0] if str(e) else type(e).__name__}", flush=True)
                    con.execute("INSERT INTO tasks_meta (key, value) VALUES ('imported', ?)", (f"{time.time():.0f}:{n}:{skipped}",))
                    _bump(con)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
    _imported = True


# --- reads -----------------------------------------------------------------------------------------------------------------------------------------------------------------
def _all(fresh: bool = False) -> dict[str, dict]:
    global _cache, _cache_ver, _checked_at
    _import_legacy()
    c = _cache
    if c is not None and not fresh and time.monotonic() - _checked_at < CHECK_EVERY_S:
        return c
    with _lock:
        with db.connect() as con:
            ver = _version(con)
            _checked_at = time.monotonic()
            if _cache is not None and ver == _cache_ver and not fresh:
                return _cache
            _cache = {r["id"]: _raw(r) for r in con.execute("SELECT * FROM tasks")}
            _cache_ver = ver
            return _cache


def list_tasks(fresh: bool = False) -> list[Task]:
    """Every task. `fresh=True` skips the cache (use it when a decision depends on what ANOTHER process may have just written)."""
    return [Task(**v) for v in _all(fresh).values()]


def get_task(task_id: str) -> Task | None:
    raw = _all().get(task_id)
    if raw is None:  # not in the cache: maybe another process created it a moment ago — ask the database (one row)
        with db.connect() as con:
            row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        raw = _raw(row) if row else None
    return Task(**raw) if raw else None


def taken_offsets() -> set[int]:
    """Port offsets in use — EXCLUDING error-state tasks (a worktree that never came up must not starve the pool), straight from the database."""
    _import_legacy()
    with db.connect() as con:
        return {int(r["port_offset"]) for r in con.execute("SELECT port_offset FROM tasks WHERE port_offset IS NOT NULL AND state != 'error'")}


# --- writes ----------------------------------------------------------------------------------------------------------------------------------------------------------------
def upsert(task: Task) -> Task:
    """Write the whole task (insert or replace). Callers that read a task, change a field or two and write it back should use `update` — this replaces the row with the snapshot."""
    task.updated_at = now_iso()
    with _write() as (con, box):
        con.execute(_UPSERT, _params(task))
    _refresh(box, {task.id: task.model_dump(mode="json")})
    return task


def update(task_id: str, fn) -> Task | None:
    """Apply `fn(task)` to the CURRENT record, atomically (a concurrent change to the same task is not overwritten — `fn` sees it). `fn` returns False for "nothing to change".
    Returns the task as it is afterwards; None if there is no such task."""
    changed: Task | None = None
    with _write() as (con, box):
        row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            box["noop"] = True
            return None
        task = Task(**_raw(row))
        if fn(task) is not False:
            task.updated_at = now_iso()
            con.execute(_UPSERT, _params(task))
            changed = task
        else:
            box["noop"] = True
    if changed is not None:
        _refresh(box, {task_id: changed.model_dump(mode="json")})
    return task


def update_many(task_ids, fn) -> int:
    """`update` for several tasks in ONE transaction. Returns how many were changed."""
    out: dict[str, dict] = {}
    with _write() as (con, box):
        for tid in task_ids:
            row = con.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            if row is None:
                continue
            task = Task(**_raw(row))
            if fn(task) is False:
                continue
            task.updated_at = now_iso()
            con.execute(_UPSERT, _params(task))
            out[tid] = task.model_dump(mode="json")
        if not out:
            box["noop"] = True
    if out:
        _refresh(box, out)
    return len(out)


def _taken_in(con) -> set[int]:
    return {int(r["port_offset"]) for r in con.execute("SELECT port_offset FROM tasks WHERE port_offset IS NOT NULL AND state != 'error'")}


def insert(task: Task, allocate=None) -> Task:
    """Create a task. With `allocate(taken_offsets) -> Ports`, the port offset is chosen inside the same transaction as the insert — nobody else can take it in between."""
    with _write() as (con, box):
        if allocate is not None:
            task.ports = allocate(_taken_in(con))
        task.updated_at = now_iso()
        con.execute(_UPSERT, _params(task))
    _refresh(box, {task.id: task.model_dump(mode="json")})
    return task


def allocate_ports(task_id: str, allocate) -> Task | None:
    """Give a task that holds no port offset one (`allocate(taken_offsets) -> Ports`), atomically; a task that already has one is returned unchanged."""
    changed: Task | None = None
    with _write() as (con, box):
        row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            box["noop"] = True
            return None
        task = Task(**_raw(row))
        if task.ports is None:
            task.ports = allocate(_taken_in(con))
            task.updated_at = now_iso()
            con.execute(_UPSERT, _params(task))
            changed = task
        else:
            box["noop"] = True
    if changed is not None:
        _refresh(box, {task_id: changed.model_dump(mode="json")})
    return task


def delete(task_id: str) -> None:
    with _write() as (con, box):
        if con.execute("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount == 0:
            box["noop"] = True
    if box.get("ver") is not None:
        _refresh(box, {task_id: None})


# --- the way back ------------------------------------------------------------------------------------------------------------------------------------------------------
def export_json(path) -> int:
    """Write the registry as a registry.json (the pre-D53 format) — for going back to an older loom, or just reading it. Returns how many tasks."""
    data = {tid: Task(**raw).model_dump(mode="json") for tid, raw in _all(fresh=True).items()}
    Path(path).write_text(json.dumps(data, indent=2, sort_keys=True))
    return len(data)


def reset_for_tests() -> None:
    """Forget the in-process state (tests that swap LOOM_HOME / the database)."""
    global _cache, _cache_ver, _checked_at, _imported
    _cache, _cache_ver, _checked_at, _imported = None, -1, 0.0, False

