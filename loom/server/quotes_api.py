"""`POST /api/quotes` — the dashboard records a passage copied from a chat (D44, core/quotes.py)."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from loom.core import quotes

router = APIRouter()


class QuoteIn(BaseModel):
    chat_id: str
    text: str
    prompts_after: int | None = None  # the user's `❯` messages after the selection, from the terminal (tells repeated text apart)
    item: int | None = None  # an exact transcript position, from a view that knows it (the copy-text panel)


@router.post("/quotes")
async def record_quote(body: QuoteIn) -> dict:
    """Off the event loop: it reads the source chat's whole transcript (can be 100+ MB)."""
    return await run_in_threadpool(
        lambda: quotes.record(body.chat_id, body.text, prompts_after=body.prompts_after, item=body.item)
    )
