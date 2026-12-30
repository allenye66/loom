"""Endpoints that let a chat (and the dashboard) read and change what is true of one chat (D50): its notes, its Q&A, and its whole profile.

    GET  /api/notes                      every note, with the chat's title / cwd / agent / project (the dashboard's "all notes")
    GET  /api/chats/{id}/notes           one chat's note
    PUT  /api/chats/{id}/notes           replace it ({text, base_updated}) — 409 + the current note if it changed since `base_updated`
    POST /api/chats/{id}/notes/append    add a line, atomically
    POST /api/notes/import               one-time import of notes a browser kept in localStorage
    GET  /api/chats/{id}/qa              the user's messages with the agent's answers ({turns}); ?turn=N one turn, ?limit=N the last N
    GET  /api/chats/{id}/profile         everything about the chat in one object (what `loom whoami` prints)
    GET  /api/chats/{id}/qa/pins         the questions the user marked ★ with the answers the agent logged (D52) — {pins}
    POST /api/chats/{id}/qa/answer       log an answer ({text, pin?}); default the newest pin still waiting.  'agent' when X-Loom-Chat is the chat, else 'user'
    POST /api/chats/{id}/qa/pins         keep a question on purpose ({question, answer?})
    PUT|DELETE /api/chats/{id}/qa/pins/{pin}    edit by hand / remove

`X-Loom-Chat` (the CLI sends $LOOM_CHAT_ID) is recorded as who wrote a note; the dashboard sends none, so its writes are 'user'.
"""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from loom.core import notes, qa, qapins, selfview, sessions
from loom.server.api import _known_chat

router = APIRouter()


class NoteIn(BaseModel):
    text: str
    base_updated: int | None = None


class NoteAppend(BaseModel):
    text: str


class NoteImport(BaseModel):
    notes: list[dict]


class QaAnswerIn(BaseModel):
    text: str
    pin: int | None = None


class QaPinIn(BaseModel):
    question: str
    answer: str | None = None


class QaPinPatch(BaseModel):
    question: str | None = None
    answer: str | None = None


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


# --- Q&A you mark (D52) ----------------------------------------------------------------------------------------------------------------------------------------------
def _qa_by(x_loom_chat: str | None, sid: str) -> str:
    """The agent itself (its CLI sends X-Loom-Chat) → 'agent'; the dashboard sends none → 'user'."""
    return "agent" if x_loom_chat and sessions.canonical_id(x_loom_chat) == sid else "user"


@router.get("/chats/{sid}/qa/pins")
def qa_pins(sid: str) -> dict:
    sid = sessions.canonical_id(sid)
    return {"pins": qapins.list_pins(sid)}


@router.post("/chats/{sid}/qa/answer")
def qa_answer(sid: str, body: QaAnswerIn, x_loom_chat: str | None = Header(None)) -> dict:
    sid = sessions.canonical_id(sid)
    _known_chat(sid)
    try:
        return {"pin": qapins.answer(sid, body.text, body.pin, by=_qa_by(x_loom_chat, sid))}
    except LookupError as e:
        raise HTTPException(404, "no marked question in this chat to answer — the user marks one with ★ (or you can keep one yourself: `loom qa add \"<question>\" \"<answer>\"`)") from e
    except qapins.AnswerLocked as e:
        raise HTTPException(409, "the user edited this answer by hand; it is not replaced") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/chats/{sid}/qa/pins")
def qa_add(sid: str, body: QaPinIn, x_loom_chat: str | None = Header(None)) -> dict:
    sid = sessions.canonical_id(sid)
    _known_chat(sid)
    try:
        return {"pin": qapins.add(sid, body.question, body.answer, by=_qa_by(x_loom_chat, sid))}
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.put("/chats/{sid}/qa/pins/{pin}")
def qa_edit(sid: str, pin: int, body: QaPinPatch) -> dict:
    sid = sessions.canonical_id(sid)
    try:
        return {"pin": qapins.edit(sid, pin, body.question, body.answer)}
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.delete("/chats/{sid}/qa/pins/{pin}")
def qa_delete(sid: str, pin: int) -> dict:
    sid = sessions.canonical_id(sid)
    if not qapins.delete(sid, pin):
        raise HTTPException(404, "no such question in this chat")
    return {"ok": True}
