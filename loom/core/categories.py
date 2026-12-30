"""Chat categories — the sidebar's groups, kept server-side so agents can see and change them.

They used to live in the browser's localStorage, which no agent (or second browser) could read; then in `~/.loom/categories.json`; since D54 they are SQLite (`categories` + `category_assign`
in `~/.loom/loom.db`) — one change is one atomic transaction instead of a whole-file read-modify-write — and the dashboard reads/writes them through the API (it still imports any legacy
localStorage categories once — see `import_state`).

`get_state()` keeps the shape every caller (and the old file) had:
    {"categories": [{"id": "cat_…", "name": "Payments", "repo": "kalendir"}, …],   # display order
     "assign": {"<chat id>": "<category id>"}}
Each category belongs to one project (`repo`, a registered repo name); categories made before projects existed may have none until the sidebar files them. A chat in no category is
"Uncategorized".

A category can be **archived** (reversible, unlike `remove`): `archived: true`, when (`archived_at`) and which chats the archive itself archived (`archived_with` — so "restore the category"
revives exactly those and not chats archived on purpose earlier). The category record keeps its id, so its message board (keyed by that id) and every chat's assignment survive untouched.
Restoring any one member chat restores the category too.

Storage notes: the display order is an explicit `position` column (new categories go first: MIN - 1; `set_order` reuses the slots the moved categories already held, the dashboard's
drag-to-reorder semantics); reads come from an in-process snapshot that our own writes drop at once and another process's writes invalidate within a second (change counter `categories.version`
in the `meta` table). The first touch imports an existing `categories.json` in one transaction, once — and LEAVES THE FILE WHERE IT IS (see core/overlay.py for why).
"""

from __future__ import annotations

import contextlib
import json
import secrets
import threading
import time
from pathlib import Path

from loom.core import db
from loom.core.config import LOOM_HOME

LEGACY_PATH = LOOM_HOME / "categories.json"
CHECK_EVERY_S = 1.0
_KEY = "categories"

_lock = threading.Lock()
_snap: tuple[int, list[dict], dict[str, str]] | None = None  # (version, categories in display order, assignments)
_checked_at = 0.0
_imported = False


# --- rows <-> the dicts callers use ------------------------------------------------------------------------------------------------------------------------------------
def _cat(r) -> dict:
    out = {"id": r["id"], "name": r["name"]}
    if r["repo"] is not None:
        out["repo"] = r["repo"]
    if r["archived"]:
        out["archived"] = True
        if r["archived_at"] is not None:
            out["archived_at"] = r["archived_at"]
        try:
            out["archived_with"] = [x for x in (json.loads(r["archived_with"]) or []) if isinstance(x, str)]
        except (TypeError, ValueError):
            out["archived_with"] = []
    return out


def _clean(c: dict) -> dict:
    """A category as the old file stored it → only the fields we keep, validated (the old reader's `clean`)."""
    out = {"id": c["id"], "name": c["name"], **({"repo": c["repo"]} if isinstance(c.get("repo"), str) else {})}
    if c.get("archived") is True:
        out["archived"] = True
        if isinstance(c.get("archived_at"), (int, float)):
            out["archived_at"] = c["archived_at"]
        out["archived_with"] = [x for x in (c.get("archived_with") or []) if isinstance(x, str)]
    return out


def _insert(con, c: dict, position: int) -> None:
    con.execute(
        "INSERT INTO categories (id, name, repo, position, archived, archived_at, archived_with) VALUES (?,?,?,?,?,?,?)",
        (c["id"], c["name"], c.get("repo"), position, 1 if c.get("archived") else 0, c.get("archived_at"), json.dumps(c.get("archived_with") or [])),
    )


@contextlib.contextmanager
def _write():
    """One write transaction (commit + bump the change counter on success, roll back on any exception) with the in-process snapshot dropped afterwards."""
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


# --- the one-time import ---------------------------------------------------------------------------------------------------------------------------------------------
def _import_legacy() -> None:
    global _imported
    if _imported:
        return
    with db.connect() as con:
        if not con.execute("SELECT value FROM meta WHERE key = ?", (f"{_KEY}.imported",)).fetchone():
            raw: dict = {}
            if LEGACY_PATH.exists():
                with contextlib.suppress(OSError, ValueError):
                    loaded = json.loads(LEGACY_PATH.read_text())
                    raw = loaded if isinstance(loaded, dict) else {}
            con.execute("BEGIN IMMEDIATE")
            try:
                if not con.execute("SELECT value FROM meta WHERE key = ?", (f"{_KEY}.imported",)).fetchone():  # another process may have won the race
                    cats = [_clean(c) for c in (raw.get("categories") or []) if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)]
                    seen: set[str] = set()
                    for i, c in enumerate(cats):
                        if c["id"] in seen:
                            continue
                        seen.add(c["id"])
                        _insert(con, c, i)
                    n_assign = 0
                    for chat_id, cat_id in (raw.get("assign") or {}).items():
                        if isinstance(cat_id, str) and cat_id in seen:
                            con.execute("INSERT OR REPLACE INTO category_assign (chat_id, category_id) VALUES (?, ?)", (chat_id, cat_id))
                            n_assign += 1
                    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"{_KEY}.imported", f"{time.time():.0f}:{len(seen)}:{n_assign}"))
                    db.meta_bump(con, f"{_KEY}.version")
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
    _imported = True


# --- reads -------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _snapshot() -> tuple[list[dict], dict[str, str]]:
    """(categories in display order, assignments) — SHARED, read-only; `get_state()` hands out copies."""
    global _snap, _checked_at
    _import_legacy()
    s = _snap
    if s is not None and time.monotonic() - _checked_at < CHECK_EVERY_S:
        return s[1], s[2]
    with _lock:
        with db.connect() as con:
            ver = db.meta_version(con, f"{_KEY}.version")
            _checked_at = time.monotonic()
            if _snap is not None and _snap[0] == ver:
                return _snap[1], _snap[2]
            cats = [_cat(r) for r in con.execute("SELECT * FROM categories ORDER BY position, rowid")]
            assign = {r["chat_id"]: r["category_id"] for r in con.execute("SELECT chat_id, category_id FROM category_assign")}
            _snap = (ver, cats, assign)
            return cats, assign


def new_id() -> str:
    """Same format the dashboard mints (`cat_<base36 ms>_<6 chars>`)."""
    ms = int(time.time() * 1000)
    b36 = ""
    while ms:
        ms, r = divmod(ms, 36)
        b36 = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + b36
    return f"cat_{b36}_{secrets.token_hex(3)}"


def get_state() -> dict:
    cats, assign = _snapshot()
    return {"categories": [dict(c) for c in cats], "assign": dict(assign)}


def _find_in(cats: list[dict], ref: str, repo: str | None) -> dict | None:
    ref = (ref or "").strip()
    if not ref:
        return None
    for c in cats:
        if c["id"] == ref:
            return c
    low = ref.lower()
    for c in cats:
        if c["name"].lower() == low and (repo is None or c.get("repo") in (None, repo)):
            return c
    return None


def find(ref: str, repo: str | None = None) -> dict | None:
    """A category by id, else by case-insensitive name. With `repo`, names only match that project's categories (plus unfiled ones) — two projects may each have a "Bugs"."""
    hit = _find_in(_snapshot()[0], ref, repo)
    return dict(hit) if hit else None


def category_of(chat_id: str, state: dict | None = None) -> dict | None:
    if state is None:
        cats, assign = _snapshot()
    else:
        cats, assign = state["categories"], state["assign"]
    cid = assign.get(chat_id)
    return next((c for c in cats if c["id"] == cid), None) if cid else None


# --- writes ------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _get(con, cat_id: str) -> dict | None:
    r = con.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
    return _cat(r) if r else None


def _add_in(con, name: str, repo: str | None, cat_id: str | None) -> dict:
    existing = _get(con, cat_id) if cat_id else None
    if existing:
        return existing
    cat = {"id": cat_id or new_id(), "name": name, **({"repo": repo} if repo else {})}
    _insert(con, cat, con.execute("SELECT COALESCE(MIN(position), 1) - 1 AS p FROM categories").fetchone()["p"])  # first in the list
    return cat


def add(name: str, repo: str | None = None, cat_id: str | None = None) -> dict:
    """Make a category. It goes first in the list (so it lands just under Uncategorized in its project's sidebar). `cat_id` lets the dashboard mint the id itself and stay optimistic."""
    name = (name or "").strip()
    if not name:
        raise ValueError("category name is empty")
    with _write() as con:
        return _add_in(con, name, repo, cat_id)


def find_or_add(ref: str, repo: str | None) -> dict:
    """The category `ref` names (id, else name within the project), made if there is none — atomically: two agents creating "Launch" at the same moment get ONE category."""
    name = (ref or "").strip()
    if not name:
        raise ValueError("category name is empty")
    with _write() as con:
        cats = [_cat(r) for r in con.execute("SELECT * FROM categories ORDER BY position, rowid")]
        return _find_in(cats, name, repo) or _add_in(con, name, repo, None)


def update(cat_id: str, *, name: str | None = None, repo: str | None = None) -> dict:
    with _write() as con:
        if _get(con, cat_id) is None:
            raise KeyError(cat_id)
        if name is not None and name.strip():
            con.execute("UPDATE categories SET name = ? WHERE id = ?", (name.strip(), cat_id))
        if repo is not None:
            con.execute("UPDATE categories SET repo = ? WHERE id = ?", (repo, cat_id))
        return _get(con, cat_id)  # type: ignore[return-value]


def archive(cat_id: str, chat_ids: list[str]) -> dict:
    """Mark a category archived, remembering the chats the archive archived. Assignments are kept."""
    with _write() as con:
        if _get(con, cat_id) is None:
            raise KeyError(cat_id)
        con.execute("UPDATE categories SET archived = 1, archived_at = ?, archived_with = ? WHERE id = ?", (time.time(), json.dumps(list(dict.fromkeys(chat_ids))), cat_id))
        return _get(con, cat_id)  # type: ignore[return-value]


def restore(cat_id: str) -> list[str]:
    """Un-archive a category; returns the chats its archive had archived (the caller revives them). A no-op (empty list) if it isn't archived."""
    with _write() as con:
        cat = _get(con, cat_id)
        if cat is None:
            raise KeyError(cat_id)
        with_ids = list(cat.get("archived_with") or [])
        con.execute("UPDATE categories SET archived = 0, archived_at = NULL, archived_with = '[]' WHERE id = ?", (cat_id,))
        return with_ids


def remove(cat_id: str) -> None:
    """Drop a category — its chats fall back to Uncategorized."""
    with _write() as con:
        con.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
        con.execute("DELETE FROM category_assign WHERE category_id = ?", (cat_id,))


def set_order(ids: list[str]) -> None:
    """New order for some categories (one project's, top to bottom). Every other category keeps its slot in the global list — the dashboard's drag-to-reorder semantics: the moved
    categories are re-dealt the positions they already held, in the new order."""
    with _write() as con:
        pos = {r["id"]: r["position"] for r in con.execute("SELECT id, position FROM categories")}
        ordered = [i for i in dict.fromkeys(ids) if i in pos]
        slots = sorted(pos[i] for i in ordered)
        for cid, p in zip(ordered, slots):
            con.execute("UPDATE categories SET position = ? WHERE id = ?", (p, cid))


def assign(chat_ids: list[str], cat_id: str | None) -> None:
    """File chats under a category, or pass None to move them back to Uncategorized."""
    with _write() as con:
        if cat_id is not None and _get(con, cat_id) is None:
            raise KeyError(cat_id)
        for cid in chat_ids:
            if cat_id is None:
                con.execute("DELETE FROM category_assign WHERE chat_id = ?", (cid,))
            else:
                con.execute("INSERT INTO category_assign (chat_id, category_id) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET category_id = excluded.category_id", (cid, cat_id))


def import_state(categories: list[dict], assignments: dict[str, str]) -> dict:
    """One-time merge of a browser's legacy localStorage categories. Idempotent and safe to run from several browsers: categories are added by id only if missing (appended in their own
    order), and a chat's assignment is taken only if the server has none for it yet."""
    with _write() as con:
        have = {r["id"] for r in con.execute("SELECT id FROM categories")}
        nxt = con.execute("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM categories").fetchone()["p"]
        for c in categories or []:
            if not (isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)):
                continue
            if c["id"] in have or not c["name"].strip():
                continue
            _insert(con, {"id": c["id"], "name": c["name"].strip(), **({"repo": c["repo"]} if isinstance(c.get("repo"), str) else {})}, nxt)
            nxt += 1
            have.add(c["id"])
        for chat_id, cat_id in (assignments or {}).items():
            if isinstance(cat_id, str) and cat_id in have:
                con.execute("INSERT OR IGNORE INTO category_assign (chat_id, category_id) VALUES (?, ?)", (chat_id, cat_id))
    return get_state()


# --- the way back ------------------------------------------------------------------------------------------------------------------------------------------------------------
def export_json(path) -> int:
    """Write the categories as a categories.json (the pre-D54 format) — for going back to an older loom, or just reading it. Returns how many categories."""
    state = get_state()
    Path(path).write_text(json.dumps(state, indent=2))
    return len(state["categories"])


def reset_for_tests() -> None:
    """Forget the in-process state (tests that swap LOOM_HOME / the database)."""
    global _snap, _checked_at, _imported
    _snap, _checked_at, _imported = None, 0.0, False
