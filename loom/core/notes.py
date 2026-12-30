"""Chat notes (D50): free text the user — and the agent — keeps about a chat. Stored in SQLite (`chat_notes`), not the browser.

They used to live in the browser's localStorage, which made them invisible to agents, lost with the browser's data, and different in every browser. Now the dashboard,
the CLI (`loom notes`) and `loom whoami` all read and write the same row, so an agent can see what you wrote about it and add to it, and you see what it wrote.

Every row carries `updated_ms` (monotonic per note) and `updated_by` ('user' or the agent's chat id). A save quotes the `updated_ms` it started from (`base_updated`) and
is refused with `Conflict` if the note has moved on and differs — the same rule as the memory editor: whoever saves must have seen what they are overwriting. Appending is
a single atomic statement, so an agent adding a line never clobbers what you typed (and vice versa).
"""

from __future__ import annotations

import time

from loom.core import db

USER = "user"


class Conflict(ValueError):
    """The note changed since the caller read it. `current` is what is stored now."""

    def __init__(self, current: dict) -> None:
        super().__init__("this note changed since you opened it (an agent or another tab edited it)")
        self.current = current


def _row(r) -> dict:
    return {"chat_id": r["chat_id"], "text": r["text"], "updated_ms": r["updated_ms"], "updated_by": r["updated_by"]}


def get(chat_id: str) -> dict | None:
    with db.connect() as con:
        r = con.execute("SELECT * FROM chat_notes WHERE chat_id = ?", (chat_id,)).fetchone()
    return _row(r) if r else None


def all_notes() -> list[dict]:
    with db.connect() as con:
        return [_row(r) for r in con.execute("SELECT * FROM chat_notes ORDER BY updated_ms DESC")]


def _next_ms(prev: int | None) -> int:
    now = int(time.time() * 1000)
    return max(now, (prev or 0) + 1)


def put(chat_id: str, text: str, *, base_updated: int | None = None, by: str = USER) -> dict | None:
    """Replace the note (empty text deletes it). With `base_updated`, refuse if the stored note is newer than that and different. Returns the stored row (None if deleted)."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            cur = con.execute("SELECT * FROM chat_notes WHERE chat_id = ?", (chat_id,)).fetchone()
            if cur and base_updated is not None and cur["updated_ms"] > base_updated and cur["text"] != text:
                raise Conflict(_row(cur))
            if not text.strip():
                con.execute("DELETE FROM chat_notes WHERE chat_id = ?", (chat_id,))
                con.execute("COMMIT")
                return None
            ms = _next_ms(cur["updated_ms"] if cur else None)
            if cur and cur["text"] == text:
                ms, by = cur["updated_ms"], cur["updated_by"]  # nothing changed: keep who wrote it and when
            con.execute(
                "INSERT INTO chat_notes (chat_id, text, updated_ms, updated_by) VALUES (?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET text = excluded.text, updated_ms = excluded.updated_ms, updated_by = excluded.updated_by",
                (chat_id, text, ms, by),
            )
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return {"chat_id": chat_id, "text": text, "updated_ms": ms, "updated_by": by}


def append(chat_id: str, text: str, *, by: str = USER) -> dict:
    """Add `text` on a new line at the end, atomically (reads and writes inside one transaction — never loses a concurrent edit)."""
    if not text.strip():
        raise ValueError("nothing to add")
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            cur = con.execute("SELECT * FROM chat_notes WHERE chat_id = ?", (chat_id,)).fetchone()
            new = (cur["text"].rstrip("\n") + "\n" + text) if cur else text
            ms = _next_ms(cur["updated_ms"] if cur else None)
            con.execute(
                "INSERT INTO chat_notes (chat_id, text, updated_ms, updated_by) VALUES (?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET text = excluded.text, updated_ms = excluded.updated_ms, updated_by = excluded.updated_by",
                (chat_id, new, ms, by),
            )
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return {"chat_id": chat_id, "text": new, "updated_ms": ms, "updated_by": by}


def import_local(items: list[dict]) -> int:
    """One-time import of the notes a browser kept in localStorage: adds a note only where the server has none (never overwrites). Returns how many were added."""
    n = 0
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            for it in items:
                cid, text = str(it.get("id") or ""), str(it.get("text") or "")
                if not cid or not text.strip():
                    continue
                cur = con.execute(
                    "INSERT OR IGNORE INTO chat_notes (chat_id, text, updated_ms, updated_by) VALUES (?,?,?,?)",
                    (cid, text, int(it.get("updated") or time.time() * 1000), USER),
                )
                n += cur.rowcount
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return n
