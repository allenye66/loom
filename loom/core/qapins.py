"""Q&A you mark (D52): the questions you chose to keep, each with the answer the AGENT logged for it.

The old Q&A listed every message you ever sent with whatever the agent said next — a hundred entries of "yea push", "open the screenshots again", tool-call counts. What you actually want to
find again is the handful of real questions. So: **you mark them, and the agent knows it.**

    mark     start the message with ★ (or `q:`) — in the dashboard's terminal, typing `$` at the start of a message turns into `★ ` (the way `#` opens a chat picker). Nothing else is ever kept.
    tell     loom's UserPromptSubmit hook sees the marked message, files the question here and attaches a short note to the agent's context: which pin this is, and how to log the answer.
    answer   the agent answers in chat as usual, then logs a standalone, skimmable version with `loom qa answer <pin>` (an API call — `POST /api/chats/{id}/qa/answer`).
    fallback if the turn ends and it logged nothing, loom takes the agent's last message as the answer (`answered_by = 'auto'`, shown as such) — the list is never a pile of empty questions.

A pin is one row of `qa_pins` (SQLite, D50): question, when asked, answer, who wrote it ('agent' | 'auto' | 'user'). The agent can also keep something on its own initiative (`loom qa add`).
"""

from __future__ import annotations

import re
import time

from loom.core import db

MARKERS = ("★", "☆")
_Q_PREFIX = re.compile(r"^\s*q:\s+", re.IGNORECASE)
MAX_QUESTION = 4000
MAX_ANSWER = 20000


class AnswerLocked(Exception):
    """The answer was written by the user (edited by hand): an agent logging again must not clobber it."""


def _from_peer(prompt: str) -> bool:
    p = (prompt or "").lstrip()
    return p.startswith("[message from another agent in loom") or p.startswith("[message from loom")


def split_marker(prompt: str) -> str | None:
    """The question text without its marker if `prompt` is marked (starts with ★ or `q:`), else None. A message another agent (or loom itself) sent is never a marked question."""
    p = (prompt or "").lstrip()
    if _from_peer(p):
        return None
    for m in MARKERS:
        if p.startswith(m):
            return p[len(m):].strip() or None
    m = _Q_PREFIX.match(p)
    if m:
        return p[m.end():].strip() or None
    return None


# --- rows -----------------------------------------------------------------------------------------------------------------------------------------------------------------------
def _pin(row, n: int | None = None) -> dict:
    d = {k: row[k] for k in ("id", "chat_id", "question", "asked_at", "answer", "answered_at", "answered_by")}
    if n is not None:
        d["n"] = n
    return d


def list_pins(chat_id: str) -> list[dict]:
    """The chat's pins, oldest first, numbered 1…N within the chat."""
    with db.connect() as con:
        rows = con.execute("SELECT * FROM qa_pins WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
    return [_pin(r, i + 1) for i, r in enumerate(rows)]


def get(chat_id: str, pin_id: int) -> dict | None:
    return next((p for p in list_pins(chat_id) if p["id"] == int(pin_id)), None)


def counts(chat_id: str) -> tuple[int, int]:
    """(pins, pins still awaiting an answer)."""
    with db.connect() as con:
        r = con.execute("SELECT COUNT(*) AS n, COALESCE(SUM(answer IS NULL), 0) AS open FROM qa_pins WHERE chat_id = ?", (chat_id,)).fetchone()
    return int(r["n"]), int(r["open"])


def counts_all() -> dict[str, tuple[int, int]]:
    with db.connect() as con:
        return {r["chat_id"]: (int(r["n"]), int(r["open"])) for r in con.execute("SELECT chat_id, COUNT(*) AS n, COALESCE(SUM(answer IS NULL), 0) AS open FROM qa_pins GROUP BY chat_id")}


def add(chat_id: str, question: str, answer: str | None = None, by: str = "agent", asked_at: float | None = None) -> dict:
    """Keep a question (and optionally its answer) — what the hook does for a marked message, and what an agent does for something it decides is worth keeping."""
    q = (question or "").strip()[:MAX_QUESTION]
    if not q:
        raise ValueError("a question is required")
    now = time.time()
    a = (answer or "").strip()[:MAX_ANSWER] or None
    with db.connect() as con:
        cur = con.execute(
            "INSERT INTO qa_pins (chat_id, question, asked_at, answer, answered_at, answered_by) VALUES (?,?,?,?,?,?)",
            (chat_id, q, asked_at or now, a, now if a else None, by if a else None),
        )
        pid = int(cur.lastrowid)
    return get(chat_id, pid)  # type: ignore[return-value]


def on_prompt(chat_id: str, prompt: str) -> dict | None:
    """The UserPromptSubmit hook: if this message is marked (★ / `q:`), keep it and return the pin; else None."""
    q = split_marker(prompt)
    if q is None:
        return None
    pins = list_pins(chat_id)
    if pins and pins[-1]["question"] == q[:MAX_QUESTION] and time.time() - pins[-1]["asked_at"] < 10:
        return pins[-1]  # the same submit seen twice
    return add(chat_id, q, by="agent")


def note(pin: dict) -> str:
    """What the agent is told about a marked message (attached to its context by the hook)."""
    return (
        f"<loom-qa>\nThe user marked this message as a question to keep (Q&A #{pin['n']}). Answer it in chat as usual. Then, at the END of your turn, log a standalone answer for the chat's Q&A list: "
        "the conclusion first, then only the facts and reasons a reader who skipped the chat needs — short enough to skim (about 150 words at most), no narration of how you found it.\n"
        f"  loom qa answer {pin['id']} <<'EOF'\n  <your answer, markdown>\n  EOF\n"
        "Log it once (after your last tool call). If this wasn't really a question, log nothing.\n</loom-qa>"
    )


def answer(chat_id: str, text: str, pin_id: int | None = None, by: str = "agent") -> dict:
    """Log the answer to a pin (default: the newest one still waiting, else the newest). `by='agent'|'auto'|'user'`. An agent/auto write never replaces an answer the user edited."""
    t = (text or "").strip()[:MAX_ANSWER]
    if not t:
        raise ValueError("an answer is required")
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            if pin_id is None:
                row = con.execute("SELECT * FROM qa_pins WHERE chat_id = ? AND answer IS NULL ORDER BY id DESC LIMIT 1", (chat_id,)).fetchone() or con.execute(
                    "SELECT * FROM qa_pins WHERE chat_id = ? ORDER BY id DESC LIMIT 1", (chat_id,)
                ).fetchone()
            else:
                row = con.execute("SELECT * FROM qa_pins WHERE chat_id = ? AND id = ?", (chat_id, int(pin_id))).fetchone()
            if row is None:
                raise LookupError("no such question in this chat")
            if by != "user" and row["answered_by"] == "user":
                raise AnswerLocked()
            if by == "auto" and row["answer"] is not None:
                raise AnswerLocked()  # the agent logged one meanwhile
            con.execute("UPDATE qa_pins SET answer = ?, answered_at = ?, answered_by = ? WHERE id = ?", (t, time.time(), by, row["id"]))
            con.execute("COMMIT")
            pid = int(row["id"])
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return get(chat_id, pid)  # type: ignore[return-value]


def edit(chat_id: str, pin_id: int, question: str | None = None, answer_text: str | None = None) -> dict:
    """The user fixing a pin by hand. An edited answer is 'user' from then on (agents don't overwrite it); an emptied answer returns the pin to 'waiting'."""
    with db.connect() as con:
        row = con.execute("SELECT * FROM qa_pins WHERE chat_id = ? AND id = ?", (chat_id, int(pin_id))).fetchone()
        if row is None:
            raise LookupError("no such question in this chat")
        if question is not None and question.strip():
            con.execute("UPDATE qa_pins SET question = ? WHERE id = ?", (question.strip()[:MAX_QUESTION], row["id"]))
        if answer_text is not None:
            a = answer_text.strip()[:MAX_ANSWER]
            if a:
                con.execute("UPDATE qa_pins SET answer = ?, answered_at = ?, answered_by = 'user' WHERE id = ?", (a, time.time(), row["id"]))
            else:
                con.execute("UPDATE qa_pins SET answer = NULL, answered_at = NULL, answered_by = NULL WHERE id = ?", (row["id"],))
    return get(chat_id, int(pin_id))  # type: ignore[return-value]


def delete(chat_id: str, pin_id: int) -> bool:
    with db.connect() as con:
        return con.execute("DELETE FROM qa_pins WHERE chat_id = ? AND id = ?", (chat_id, int(pin_id))).rowcount > 0


def waiting(chat_id: str) -> list[dict]:
    return [p for p in list_pins(chat_id) if p["answer"] is None]


# --- the fallback -------------------------------------------------------------------------------------------------------------------------------------------------------
def auto_answer(chat_id: str, last_text: str, last_ts: float | None) -> int:
    """The turn ended. For each pin still unanswered whose question this turn's reply followed, log the agent's last message as the answer (marked 'auto'). Returns how many."""
    n = 0
    for p in waiting(chat_id):
        if last_text.strip() and (last_ts is None or last_ts >= p["asked_at"] - 1):
            try:
                answer(chat_id, last_text, p["id"], by="auto")
                n += 1
            except (AnswerLocked, LookupError):
                pass
    return n
