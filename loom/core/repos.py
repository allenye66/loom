"""Registry of known repos (name -> root) so the dashboard can list them.

SQLite since D54 (`repos` in `~/.loom/loom.db`; it was `repos.json`): registering is one transaction, so two registrations at the same moment cannot lose each other. Reads come from an
in-process snapshot (the callers resolve a chat's repo from its cwd — per request, sometimes per chat) that our own writes drop at once and another process's writes invalidate within a
second (change counter `repos.version` in `meta`). The first touch imports an existing `repos.json` in one transaction, once, and LEAVES THE FILE WHERE IT IS (see core/overlay.py).
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from pathlib import Path

from loom.core import db
from loom.core.config import LOOM_HOME, load_repo_config

LEGACY_PATH = LOOM_HOME / "repos.json"
CHECK_EVERY_S = 1.0
_KEY = "repos"

_lock = threading.Lock()
_snap: tuple[int, list[dict]] | None = None
_checked_at = 0.0
_imported = False


def _row(r) -> dict:
    out = {"name": r["name"], "root": r["root"], "base_branch": r["base_branch"]}
    if r["hidden"]:
        out["hidden"] = True
    return out


@contextlib.contextmanager
def _write():
    global _snap, _checked_at
    _import_legacy()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            db.meta_bump(con, f"{_KEY}.version")
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    with _lock:
        _snap, _checked_at = None, 0.0


def _import_legacy() -> None:
    global _imported
    if _imported:
        return
    with db.connect() as con:
        if not con.execute("SELECT value FROM meta WHERE key = ?", (f"{_KEY}.imported",)).fetchone():
            data: dict = {}
            if LEGACY_PATH.exists():
                with contextlib.suppress(OSError, ValueError):
                    loaded = json.loads(LEGACY_PATH.read_text())
                    data = loaded if isinstance(loaded, dict) else {}
            con.execute("BEGIN IMMEDIATE")
            try:
                if not con.execute("SELECT value FROM meta WHERE key = ?", (f"{_KEY}.imported",)).fetchone():  # another process may have won the race
                    n = 0
                    for name, v in data.items():
                        if isinstance(v, dict) and isinstance(v.get("root"), str):
                            con.execute(
                                "INSERT OR REPLACE INTO repos (name, root, base_branch, hidden) VALUES (?,?,?,?)",
                                (str(v.get("name") or name), v["root"], str(v.get("base_branch") or "main"), 1 if v.get("hidden") else 0),
                            )
                            n += 1
                    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"{_KEY}.imported", f"{time.time():.0f}:{n}"))
                    db.meta_bump(con, f"{_KEY}.version")
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
    _imported = True


def _all() -> list[dict]:
    global _snap, _checked_at
    _import_legacy()
    s = _snap
    if s is not None and time.monotonic() - _checked_at < CHECK_EVERY_S:
        return s[1]
    with _lock:
        with db.connect() as con:
            ver = db.meta_version(con, f"{_KEY}.version")
            _checked_at = time.monotonic()
            if _snap is not None and _snap[0] == ver:
                return _snap[1]
            rows = [_row(r) for r in con.execute("SELECT * FROM repos ORDER BY name")]  # alphabetical, as the old sorted file read back
            _snap = (ver, rows)
            return rows


def _git_toplevel(root: str) -> str:
    p = Path(root).expanduser()
    if not p.is_dir():
        raise ValueError(f"no such directory: {root}")
    r = subprocess.run(["git", "-C", str(p), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise ValueError(f"not a git repository: {p}")
    return r.stdout.strip()


def register(root: str) -> dict:
    """Add (or refresh) a project: any git repo, registered at its top level. A `.loom.yaml`
    is optional (see load_repo_config). The name is the dashboard's project key, so a
    different repo with the same name is refused rather than silently replacing the first."""
    cfg = load_repo_config(_git_toplevel(root))
    with _write() as con:
        existing = con.execute("SELECT root FROM repos WHERE name = ?", (cfg.name,)).fetchone()
        if existing and existing["root"] != cfg.root:
            raise ValueError(
                f"a project named {cfg.name!r} is already registered at {existing['root']} — "
                "give this one a different `name:` in its .loom.yaml"
            )
        # Adding a project again is a deliberate "I want it" — it comes back if it was hidden.
        con.execute(
            "INSERT INTO repos (name, root, base_branch, hidden) VALUES (?, ?, ?, 0) ON CONFLICT(name) DO UPDATE SET root = excluded.root, base_branch = excluded.base_branch, hidden = 0",
            (cfg.name, cfg.root, cfg.base_branch),
        )
    return {"name": cfg.name, "root": cfg.root, "base_branch": cfg.base_branch}


def list_repos(include_hidden: bool = True) -> list[dict]:
    """Registered projects. Internal callers resolve a chat's repo from its cwd, so they want all of
    them (a hidden project's chats still run); the dashboard's list asks for the visible ones."""
    return [dict(r) for r in _all() if include_hidden or not r.get("hidden")]


def set_hidden(name: str, hidden: bool) -> dict:
    """Hide a project from the dashboard (or bring it back). Nothing is deleted or stopped: its
    worktrees, chats and running agents are untouched — it's just out of the sidebar, ⌘K and
    notifications. Reversible; re-adding the project also un-hides it."""
    with _write() as con:
        if con.execute("UPDATE repos SET hidden = ? WHERE name = ?", (1 if hidden else 0, name)).rowcount == 0:
            raise ValueError(f"unknown project '{name}'")
        return _row(con.execute("SELECT * FROM repos WHERE name = ?", (name,)).fetchone())


def export_json(path) -> int:
    """Write the repos as a repos.json (the pre-D54 format). Returns how many."""
    data = {r["name"]: r for r in _all()}
    Path(path).write_text(json.dumps(data, indent=2, sort_keys=True))
    return len(data)


def reset_for_tests() -> None:
    """Forget the in-process state (tests that swap LOOM_HOME / the database)."""
    global _snap, _checked_at, _imported
    _snap, _checked_at, _imported = None, 0.0, False
