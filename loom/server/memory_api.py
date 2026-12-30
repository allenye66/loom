"""Memory management endpoints (core/memory.py, D49).

    GET  /api/memory                       every scope (global, each project, stray dirs) with its counts + always-on cost
    GET  /api/memory/scope?id=<scope id>   one scope's full inventory (files with flags, the index, instruction files)
    GET  /api/memory/file?path=…           a file's content + the hash an edit must quote
    PUT  /api/memory/file                  edit a memory file (refused if it changed since you opened it)
    POST /api/memory/action                keep | unkeep | archive | delete | index | restore — each result per path
    GET  /api/memory/trash                 what can still be restored
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from loom.core import memory

router = APIRouter()


class FileWrite(BaseModel):
    path: str
    content: str
    expect_sha: str


class ActionIn(BaseModel):
    action: Literal["keep", "unkeep", "archive", "delete", "index", "restore"]
    paths: list[str] = []
    trash_id: str | None = None


@router.get("/memory")
def memory_overview() -> dict:
    return {"scopes": memory.overview()}


@router.get("/memory/scope")
def memory_scope(id: str) -> dict:
    try:
        return memory.inventory(id)
    except KeyError as e:
        raise HTTPException(404, f"unknown memory scope '{id}'") from e


@router.get("/memory/file")
def memory_file(path: str) -> dict:
    try:
        return memory.read_file(path)
    except memory.MemoryProblem as e:
        raise HTTPException(400, str(e)) from e


@router.put("/memory/file")
def memory_write(body: FileWrite) -> dict:
    try:
        return memory.write_file(body.path, body.content, body.expect_sha)
    except memory.Conflict as e:
        raise HTTPException(409, str(e)) from e
    except memory.MemoryProblem as e:
        raise HTTPException(400, str(e)) from e


@router.post("/memory/action")
def memory_action(body: ActionIn) -> dict:
    if body.action == "restore":
        try:
            return {"results": [{"trash_id": body.trash_id, "ok": True, **memory.restore(body.trash_id or "")}]}
        except memory.MemoryProblem as e:
            raise HTTPException(400, str(e)) from e
    fn = {"keep": memory.keep, "unkeep": lambda p: memory.keep(p, False), "archive": memory.archive, "delete": memory.delete, "index": memory.add_to_index}[body.action]
    results = []
    for p in body.paths:
        try:
            results.append({"path": p, "ok": True, **fn(p)})
        except memory.MemoryProblem as e:
            results.append({"path": p, "ok": False, "error": str(e)})
    return {"results": results}


@router.get("/memory/trash")
def memory_trash() -> dict:
    return {"trash": memory.trash_list()}
