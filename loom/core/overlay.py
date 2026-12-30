"""The chat overlay (D51): everything loom — or an agent — has set about a chat, in SQLite (`chat_overlay`) instead of `chats.json`.

The old file was rewritten IN FULL (135 KB, 663 chats) on every change, by a read-modify-write nothing locked: two server threads changing different chats at the same moment could
lose one update, and every worker prompt (it stamps `turn_at`) paid for the rewrite. Now one change is one atomic row update (`BEGIN IMMEDIATE`: read, merge, write — across threads and
processes), the important attributes are real columns (name, starred, muted, hidden, archived, reports_to, lead, tags, …) so they can be queried and indexed, and everything else
lives in a JSON `extra` column so a new attribute needs no migration.

The three functions callers use — `overlay_all()`, `get_overlay(sid)`, `set_overlay(sid, patch)` (re-exported by core/sessions.py) — keep their shape: a chat's overlay is a plain dict,
a key that was never set is simply absent, `None` clears a key (it reads back as absent), and an explicit `False` is kept (readers treat it like absent). That is what made this swap
invisible to the ~75 places that read the overlay.

Reads come from an in-process cache (hot loops call `get_overlay` per chat: it must not open a database connection each time). A write through this process refreshes it at once;
a write by ANOTHER process is noticed within `CHECK_EVERY_S` by the change counter in `overlay_meta`.

The first time anything touches the overlay, an existing `chats.json` is imported — and LEFT EXACTLY WHERE IT WAS (loom no longer reads or writes it; it is the backup). Not renamed: a second loom
that is still running the old code (the user's live one while a worktree's dev stack starts the new code on the same `~/.loom`) would find the file gone, start a new one holding one chat and later
lose the rest. `export_json()` (`loom overlay-export`) writes the overlay back out in the old format — the way back if you ever need to run an older loom.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path

from loom.core import db
from loom.core.config import LOOM_HOME

LEGACY_PATH = LOOM_HOME / "chats.json"
CHECK_EVERY_S = 1.0

BOOL_COLS = ("starred", "muted", "hidden", "archived", "deleted", "lead")
REAL_COLS = ("archived_at", "opened_at", "turn_at")
INT_COLS = ("pr",)
JSON_COLS = ("tags", "last_report")
TEXT_COLS = ("name", "mode", "agent", "model", "effort", "terminal_backend", "description", "spawned_by", "reports_to", "agent_session_id", "orig_dir")
COLUMNS = BOOL_COLS + REAL_COLS + INT_COLS + JSON_COLS + TEXT_COLS
_COLSET = frozenset(COLUMNS)

_lock = threading.Lock()
_cache: dict | None = None
_cache_ver = -1
_checked_at = 0.0
_imported = False


# --- row <-> dict ----------------------------------------------------------------------------------------------------------------------------------------------------
def _to_dict(row) -> dict:
    d: dict = {}
    for c in COLUMNS:
        v = row[c]
        if v is None:
            continue
        if c in BOOL_COLS:
            v = bool(v)
        elif c in JSON_COLS:
            try:
                v = json.loads(v)
            except (TypeError, ValueError):
                continue
        d[c] = v
    with contextlib.suppress(TypeError, ValueError):
        for k, v in (json.loads(row["extra"]) or {}).items():
            d[k] = v
    return d


def _to_params(chat_id: str, d: dict) -> tuple:
    """(chat_id, *columns, extra_json, updated) for the dict — None values are dropped (they mean "not set")."""
    vals = []
    for c in COLUMNS:
        v = d.get(c)
        if v is None:
            vals.append(None)
        elif c in BOOL_COLS:
            vals.append(1 if v else 0)
        elif c in JSON_COLS:
            vals.append(json.dumps(v, separators=(",", ":")))
        else:
            vals.append(v)
    extra = {k: v for k, v in d.items() if k not in _COLSET and v is not None}
    return (chat_id, *vals, json.dumps(extra, separators=(",", ":")), time.time())


_UPSERT = (
    f"INSERT INTO chat_overlay (chat_id, {', '.join(COLUMNS)}, extra, updated) VALUES ({', '.join('?' * (len(COLUMNS) + 3))}) "
    f"ON CONFLICT(chat_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in COLUMNS)}, extra = excluded.extra, updated = excluded.updated"
)


def _bump(con) -> None:
    con.execute("INSERT INTO overlay_meta (key, value) VALUES ('version', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")


def _version(con) -> int:
    r = con.execute("SELECT value FROM overlay_meta WHERE key = 'version'").fetchone()
    return int(r["value"]) if r else 0


# --- the one-time import ---------------------------------------------------------------------------------------------------------------------------------------
def _import_legacy() -> None:
    """Fold chats.json into the table once (all in one transaction); the file is not touched. Safe to run from several processes at once."""
    global _imported
    if _imported:
        return
    with db.connect() as con:
        done = con.execute("SELECT value FROM overlay_meta WHERE key = 'imported'").fetchone()
        if not done:
            data: dict = {}
            if LEGACY_PATH.exists():
                with contextlib.suppress(OSError, ValueError):
                    loaded = json.loads(LEGACY_PATH.read_text())
                    data = loaded if isinstance(loaded, dict) else {}
            con.execute("BEGIN IMMEDIATE")
            try:
                if not con.execute("SELECT value FROM overlay_meta WHERE key = 'imported'").fetchone():  # another process may have won the race
                    for cid, d in data.items():
                        if isinstance(d, dict):
                            con.execute(_UPSERT, _to_params(str(cid), d))
                    con.execute("INSERT INTO overlay_meta (key, value) VALUES ('imported', ?)", (f"{time.time():.0f}:{len(data)}",))
                    _bump(con)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
    _imported = True


# --- the three functions ---------------------------------------------------------------------------------------------------------------------------------------
def _load(con, ver: int) -> dict:
    global _cache, _cache_ver
    _cache = {r["chat_id"]: _to_dict(r) for r in con.execute("SELECT * FROM chat_overlay")}
    _cache_ver = ver
    return _cache


def overlay_all() -> dict:
    """{chat id → that chat's overlay dict}. Treat it as READ-ONLY (it is the shared cache); `set_overlay` is how you change one."""
    global _checked_at
    _import_legacy()
    now = time.monotonic()
    c = _cache
    if c is not None and now - _checked_at < CHECK_EVERY_S:
        return c
    with _lock:
        with db.connect() as con:
            ver = _version(con)
            _checked_at = time.monotonic()
            if _cache is not None and ver == _cache_ver:
                return _cache
            return _load(con, ver)


def get_overlay(sid: str) -> dict:
    """A copy of one chat's overlay ({} if it has none) — safe to modify."""
    return dict(overlay_all().get(sid) or {})


def set_overlay(sid: str, patch: dict) -> dict:
    """Merge `patch` into the chat's overlay, atomically (read, merge, write in one transaction — concurrent writers never lose each other's changes). `None` clears a key.
    Returns the merged overlay (None values included, as the old file-backed version did)."""
    global _cache, _cache_ver, _checked_at
    _import_legacy()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT * FROM chat_overlay WHERE chat_id = ?", (sid,)).fetchone()
            cur = _to_dict(row) if row else {}
            cur.update(patch)
            con.execute(_UPSERT, _to_params(sid, cur))
            _bump(con)
            ver = _version(con)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    with _lock:  # refresh the in-process cache at once (copy-on-write: readers holding the old dict are unaffected)
        base = dict(_cache) if (_cache is not None and _cache_ver == ver - 1) else None
        if base is not None:
            base[sid] = {k: v for k, v in cur.items() if v is not None}
            _cache, _cache_ver = base, ver
        else:
            _cache = None  # another process wrote in between: reload on the next read
        _checked_at = 0.0 if base is None else time.monotonic()
    return cur


# --- the way back ----------------------------------------------------------------------------------------------------------------------------------------------
def export_json(path) -> int:
    """Write the overlay as a chats.json (the pre-D51 format) — for going back to an older loom or just reading it. Returns how many chats."""
    out = dict(overlay_all())
    Path(path).write_text(json.dumps(out, indent=2, sort_keys=True))
    return len(out)


def reset_for_tests() -> None:
    """Forget the in-process state (tests that swap LOOM_HOME / the database)."""
    global _cache, _cache_ver, _checked_at, _imported
    _cache, _cache_ver, _checked_at, _imported = None, -1, 0.0, False
