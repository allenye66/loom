"""Tell an agent while its worktree's `setup:` is still installing (D42), so it doesn't conclude the repo is broken.

Setup now runs in the background while the chat is already open (core/setuprun.py). An agent that runs the tests or the dev server in that window
sees "module not found" and may "fix" a perfectly good repo. So its per-message context (core/workspace.prompt_context, the UserPromptSubmit hook)
says deps are still installing — once — and once more when it finishes or fails. Cache-only and cheap: a stat of the status file; never waits.
"""

from __future__ import annotations

import time

from loom.core import db, registry, setuprun


def _task_for(chat_id: str):
    # Registry only (it's mtime-cached): the manager.task_for_chat fallback scans the whole transcript index, far too heavy for a hook.
    return next((t for t in registry.list_tasks() if t.chat_id == chat_id), None)


def _load(key: str) -> str | None:
    try:
        with db.connect() as con:
            r = con.execute("SELECT ws_hash FROM ctx_state WHERE key = ?", (key,)).fetchone()
        return r["ws_hash"] if r else None
    except Exception:  # noqa: BLE001
        return None


def _save(key: str, value: str) -> None:
    with db.connect() as con:
        con.execute(
            "INSERT INTO ctx_state (key, ws_hash, updated) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET ws_hash = excluded.ws_hash, updated = excluded.updated",
            (key, value, time.time()),
        )


def note(chat_id: str, session_id: str | None = None) -> str:
    """The setup note to attach to this chat's next message ("" = nothing to say). Told once per run and state: when the agent first sees setup
    running, then when that run finishes. A run that finished before the agent ever heard of it (the common, fast case) is never mentioned;
    one that failed always is. Never raises."""
    try:
        task = _task_for(chat_id)
        if not task:
            return ""
        st = setuprun.status(task.id)
        if not st:
            return ""
        status = st.get("status")
        sig = f"{status}@{int(st.get('started_at') or 0)}"
        key = f"{chat_id}:{session_id or '-'}:setup"
        prev = _load(key)
        if prev == sig:
            return ""
        _save(key, sig)
        log = st.get("log_path") or setuprun.log_path(task.id)
        if status == "running":
            return (
                f"Setup is still running in this worktree ({setuprun.describe(st)}). Dependencies (node_modules, .venv, generated files) may be missing or "
                "half-installed until it finishes, so the tests or the dev server can fail with missing modules — that does NOT mean the repo is broken, "
                f"so don't try to fix it by reinstalling or editing around it. You can keep reading and editing code meanwhile. Log: {log}. "
                "You'll be told when it finishes."
            )
        if status == "done":
            return f"Setup finished ({setuprun.describe(st)}) — dependencies are ready." if prev and prev.startswith("running@") else ""
        # failed | timeout | interrupted: always worth knowing
        return (
            f"Setup {setuprun.describe(st)}. The worktree may be missing dependencies, so failures about missing modules or files are probably "
            f"because of that, not your code. Read the log ({log}); `loom setup` runs it again."
        )
    except Exception:  # noqa: BLE001 — a hint must never break a prompt
        return ""
