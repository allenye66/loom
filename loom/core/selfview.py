"""Everything about a chat, in one place (D50): what `loom whoami` shows and `GET /api/chats/{id}/profile` returns.

The goal is agents that know themselves — their name, state, tags, notes, team, category, artifacts, open questions to the user, what is running — and can change any of it with a
command. This gathers the pieces from where they live (the chat overlay, SQLite, the task registry) so an agent doesn't have to run six commands to learn what is true of it.
"""

from __future__ import annotations

import contextlib

from loom.core import artifacts, categories, inbox, notes, qapins, recovery, registry, sessions, setuprun, teams, terminals


def _ref(chat_id: str | None) -> dict | None:
    if not chat_id:
        return None
    ov = sessions.get_overlay(chat_id)
    return {"id": chat_id, "name": teams.name_of(chat_id) or chat_id[:8], "archived": bool(ov.get("archived"))}


def profile(sid: str) -> dict:
    row = next((c for c in sessions.list_chats(scope="all", tab="all") if c["id"] == sid), None) or {}
    ov = sessions.get_overlay(sid)
    task = next((t for t in registry.list_tasks() if t.chat_id == sid), None)
    cwd = (task.worktree_path if task else None) or row.get("cwd")
    out: dict = {
        "id": sid,
        "name": ov.get("name"),
        "title": row.get("display_title") or row.get("title"),
        "project": row.get("repo") or (task.repo if task else None),
        "task": task.id if task else row.get("task"),
        "branch": (task.branch if task else None) or row.get("branch"),
        "worktree": cwd,
        "agent": row.get("agent") or ov.get("agent"),
        "model": None,
        "effort": None,
        "state": {"archived": bool(ov.get("archived")), "starred": bool(ov.get("starred")), "muted": bool(ov.get("muted")), "hidden": bool(ov.get("hidden"))},
        "tags": ov.get("tags") or [],
        "description": ov.get("description"),
        "pinned_pr": ov.get("pr"),
        "prs": row.get("prs") or [],
        "last_active": row.get("last_active"),
    }
    with contextlib.suppress(Exception):
        s = terminals.chat_settings(sid, cwd)
        out["model"], out["effort"] = s.get("model"), s.get("effort")
    cat = categories.category_of(sid)
    out["category"] = {"id": cat["id"], "name": cat["name"]} if cat else None
    out["spawned_by"] = _ref(ov.get("spawned_by"))
    ovall = sessions.overlay_all()
    kids = teams.workers_of(sid, include_archived=True, ov=ovall)
    out["team"] = {
        "reports_to": _ref(ov.get("reports_to")),
        "lead": teams.is_lead(sid, ovall),
        "workers": [_ref(k) for k in kids],
        "last_report": ov.get("last_report"),
    }
    n = notes.get(sid)
    out["notes"] = {"text": n["text"], "lines": len(n["text"].splitlines()), "updated_ms": n["updated_ms"], "updated_by": n["updated_by"]} if n else None
    pins = qapins.list_pins(sid)
    out["qa"] = {"kept": len(pins), "waiting": [{"pin": p["id"], "question": p["question"][:200]} for p in pins if p["answer"] is None]}
    arts = artifacts.list_chat(sid)
    out["artifacts"] = {"count": len(arts), "recent": [a.get("title") or a.get("ref") for a in arts[:5]]}
    out["notifications"] = {"open": [{"id": i["id"], "text": i["text"]} for i in inbox.open_for_chat(sid)]}
    out["recovery"] = recovery.snapshot().get(sid)
    if task:
        st = setuprun.status(task.id)
        out["setup"] = {"status": st.get("status"), "text": setuprun.describe(st)} if st else None
        out["dev_stack"] = {"state": task.state.value, "ports": task.ports.model_dump() if task.ports else None, "services": [s.name for s in task.services]}
    else:
        out["setup"], out["dev_stack"] = None, None
    return out
