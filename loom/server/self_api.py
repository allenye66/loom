"""Endpoints that let a chat (and the dashboard) read and change what is true of one chat (D50): its notes, its Q&A, and its whole profile.

    GET  /api/notes                      every note, with the chat's title / cwd / agent / project (the dashboard's "all notes")
    GET  /api/chats/{id}/notes           one chat's note
    PUT  /api/chats/{id}/notes           replace it ({text, base_updated}) — 409 + the current note if it changed since `base_updated`
    POST /api/chats/{id}/notes/append    add a line, atomically
    POST /api/notes/import               one-time import of notes a browser kept in localStorage
    GET  /api/chats/{id}/qa              the user's messages with the agent's answers ({turns}); ?turn=N one turn, ?limit=N the last N
    GET  /api/chats/{id}/profile         everything about the chat in one object (what `loom whoami` prints)

`X-Loom-Chat` (the CLI sends $LOOM_CHAT_ID) is recorded as who wrote a note; the dashboard sends none, so its writes are 'user'.
"""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from loom.core import notes, qa, selfview, sessions
from loom.server.api import _known_chat

router = APIRouter()


class NoteIn(BaseModel):
    text: str
    base_updated: int | None = None


class NoteAppend(BaseModel):
    text: str


class NoteImport(BaseModel):
    notes: list[dict]


def _by(x_loom_chat: str | None, sid: str) -> str:
    return sessions.canonical_id(x_loom_chat) if x_loom_chat else notes.USER


@router.get("/notes")
def all_notes() -> dict:
    rows = {c["id"]: c for c in sessions.list_chats(scope="all", tab="all")}
    out = []
    for n in notes.all_notes():
        c = rows.get(n["chat_id"]) or {}
        out.append({"id": n["chat_id"], "text": n["text"], "updated": n["updated_ms"], "updated_by": n["updated_by"],
                    "title": c.get("name") or c.get("display_title") or n["chat_id"][:8], "cwd": c.get("cwd"), "agent": c.get("agent"), "repo": c.get("repo")})
    return {"notes": out}


@router.get("/chats/{sid}/notes")
def get_note(sid: str) -> dict:
    sid = sessions.canonical_id(sid)
    n = notes.get(sid)
    return {"note": ({"text": n["text"], "updated": n["updated_ms"], "updated_by": n["updated_by"]} if n else None)}


@router.put("/chats/{sid}/notes")
def put_note(sid: str, body: NoteIn, x_loom_chat: str | None = Header(None)) -> dict:
    sid = sessions.canonical_id(sid)
    _known_chat(sid)
    try:
        n = notes.put(sid, body.text, base_updated=body.base_updated, by=_by(x_loom_chat, sid))
    except notes.Conflict as e:
        raise HTTPException(409, detail={"message": str(e), "current": {"text": e.current["text"], "updated": e.current["updated_ms"], "updated_by": e.current["updated_by"]}}) from e
    return {"note": ({"text": n["text"], "updated": n["updated_ms"], "updated_by": n["updated_by"]} if n else None)}


@router.post("/chats/{sid}/notes/append")
def append_note(sid: str, body: NoteAppend, x_loom_chat: str | None = Header(None)) -> dict:
    sid = sessions.canonical_id(sid)
    _known_chat(sid)
    try:
        n = notes.append(sid, body.text, by=_by(x_loom_chat, sid))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"note": {"text": n["text"], "updated": n["updated_ms"], "updated_by": n["updated_by"]}}


@router.post("/notes/import")
def import_notes(body: NoteImport) -> dict:
    return {"imported": notes.import_local(body.notes)}


@router.get("/chats/{sid}/qa")
async def chat_qa(sid: str, turn: int | None = None, limit: int | None = None) -> dict:
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    items = await run_in_threadpool(sessions.get_transcript, sid)
    turns = await run_in_threadpool(qa.build_qa, items)
    total = len(turns)
    if turn is not None:
        turns = [t for t in turns if t["n"] == turn]
    elif limit:
        turns = turns[-limit:]
    return {"total": total, "turns": turns}


@router.get("/chats/{sid}/profile")
async def chat_profile(sid: str) -> dict:
    sid = sessions.canonical_id(sid)
    await run_in_threadpool(_known_chat, sid)
    return await run_in_threadpool(selfview.profile, sid)
