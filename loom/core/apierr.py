"""Why a Claude turn ended on an API error — and whether trying again can help (D45).

When the API fails, Claude retries on its own (10 times, backed off) and then gives up: the turn stops, the agent sits at its prompt, and the transcript
gets a synthetic assistant record flagged `isApiErrorMessage` holding the text you'd see on screen ("API Error: 529 Overloaded…"). core/recovery.py
decides what to do about it; this module only answers two questions: WHAT happened (`classify`) and is it still the last thing in the chat (`last_error`).

Classified from the MESSAGE TEXT first, because the record's own `error` field can't be trusted to separate the cases — across 276 real records `rate_limit`
covers both "You've hit your weekly limit" (retrying is pointless) and "Server is temporarily limiting requests (not your usage limit)" (retrying is the
fix), and a few limit messages arrive as `server_error`. The field is only the fallback when the text says nothing.

  transient  a network / server hiccup — worth retrying: dropped or refused connections, DNS, timeouts, 5xx / 529 overloaded, "your computer went to sleep",
             the server rate-limiting requests (not your usage)
  usage      you ran out of something (weekly / model limit, credits, quota): resets on its own or needs a human decision — never retried
  auth       logged out / bad key: needs /login — never retried
  model      the model doesn't exist or you have no access: needs /model — never retried
  context    the conversation no longer fits: needs /compact — never retried
  other      anything else that says "invalid" — a retry would hit the same wall
  unknown    an error nobody taught us: retried, but gently (recovery caps it lower)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from loom.core import sessions

TAIL_BYTES = 256 * 1024  # how much of the end of a transcript to read (a transcript can be tens of MB; the last turn is at the very end)

# order matters: the first rule that matches wins
_NOT_USAGE = re.compile(r"not your usage limit|temporarily limiting requests", re.I)
_USAGE = re.compile(
    r"(?:you['’]ve|you have) (?:hit|reached) your [^.\n]{0,60}?limit|out of (?:extra )?usage|usage[- ]credits|credit balance is too low|"
    r"weekly limit|5-hour limit|session limit|usage limit|quota",
    re.I,
)
_AUTH = re.compile(r"/login|login expired|authentication|invalid (?:x-)?api[- ]key|oauth token|\b401\b|not logged in|unauthori[sz]ed", re.I)
_MODEL = re.compile(r"issue with the selected model|model_not_found|may not exist or you may not have access|model .{0,40}(?:not found|does not exist)", re.I)
_CONTEXT = re.compile(r"prompt is too long|context (?:window|length)|input is too long|exceeds the (?:maximum|context)|too many tokens|max_output_tokens", re.I)
_INVALID = re.compile(r"invalid[_ ]request|content policy|usage policy|violates", re.I)
_TRANSIENT = re.compile(
    r"\b5\d\d\b|overloaded|timed? ?out|timeout|connection (?:lost|closed|refused|error|reset)|can['’]?t reach the api|unable to connect|"
    r"enotfound|econn\w+|eproto|etimedout|ehostunreach|enetunreach|failedtoopensocket|socket connection was closed|socket hang up|"
    r"went to sleep|while your computer was asleep|stream idle|partial response|internal server error|bad gateway|service unavailable|"
    r"gateway|try again|temporar|rate limited|rate limit|network|server error|mid-response|stopped arriving|connection dropped",
    re.I,
)
_RESET = re.compile(r"resets?\s+(?:at\s+)?([^·\n]+?)\s*(?:·|$)", re.I | re.M)

ADVICE = {
    "usage": "It resets on its own — or switch model with /model, or add credits. loom won't retry this one.",
    "auth": "Run /login in this chat. loom won't retry this one.",
    "model": "That model isn't available to you — switch with /model. loom won't retry this one.",
    "context": "The conversation no longer fits — run /compact (or /clear). loom won't retry this one.",
    "other": "Retrying would hit the same error, so loom won't.",
}


@dataclass(frozen=True)
class Verdict:
    kind: str  # transient | usage | auth | model | context | other | unknown
    retry: bool  # does trying again have a chance?
    label: str  # a few words for a chip / notification: "529 overloaded", "connection lost", "weekly limit"
    reset: str | None = None  # when a usage limit resets, as Claude printed it ("9pm (America/Los_Angeles)")

    @property
    def advice(self) -> str:
        return ADVICE.get(self.kind, "")


def _label(text: str, kind: str) -> str:
    """A short human name for the error — what a chip says."""
    t = text.lower()
    for pat, name in (
        (r"weekly limit", "weekly limit"),
        (r"fable limit|model limit|your [^.\n·]{1,30} limit", "usage limit"),
        (r"out of (?:extra )?usage|usage[- ]credits|credit balance", "out of credits"),
        (r"/login|login expired|authentication|401", "login expired"),
        (r"selected model|model_not_found", "model unavailable"),
        (r"prompt is too long|context", "conversation too long"),
        (r"\b(5\d\d)\b[^.\n]{0,12}(overloaded)?", None),
        (r"overloaded", "overloaded"),
        (r"went to sleep|computer was asleep", "computer slept"),
        (r"mid-response", "connection lost mid-response"),
        (r"enotfound|can['’]?t reach", "can't reach the API"),
        (r"timed? ?out|timeout|stream idle", "timed out"),
        (r"temporarily limiting|rate limit", "server rate-limiting"),
        (r"refused|econnrefused|unable to connect|failedtoopensocket|eproto|socket", "can't connect to the API"),
    ):
        m = re.search(pat, t)
        if m:
            if name is None:
                code = m.group(1)
                return f"{code} overloaded" if code == "529" or "overloaded" in t else f"server error {code}"
            return name
    return {"transient": "API error", "unknown": "API error"}.get(kind, "error")


def classify(text: str, field: str | None = None) -> Verdict:
    """What kind of failure is `text` (what Claude printed), and is a retry worth it? `field` = the record's `error` field, used only as the fallback."""
    t = (text or "").strip()
    reset = None
    if _NOT_USAGE.search(t):
        return Verdict("transient", True, "server rate-limiting")
    if _USAGE.search(t):
        m = _RESET.search(t)
        reset = m.group(1).strip() if m else None
        return Verdict("usage", False, _label(t, "usage"), reset)
    if _AUTH.search(t):
        return Verdict("auth", False, "login expired")
    if _MODEL.search(t):
        return Verdict("model", False, "model unavailable")
    if _CONTEXT.search(t):
        return Verdict("context", False, "conversation too long")
    if _TRANSIENT.search(t):
        return Verdict("transient", True, _label(t, "transient"))
    if _INVALID.search(t):
        return Verdict("other", False, "invalid request")
    # the text says nothing we recognise: lean on the record's own field
    f = (field or "").lower()
    if f == "server_error":
        return Verdict("transient", True, "server error")
    if f == "rate_limit":
        return Verdict("transient", True, "rate-limited")  # a usage limit would have said so above
    if f == "authentication_failed":
        return Verdict("auth", False, "login expired")
    if f == "model_not_found":
        return Verdict("model", False, "model unavailable")
    if f in ("invalid_request", "billing_error"):
        return Verdict("usage" if f == "billing_error" else "other", False, "billing problem" if f == "billing_error" else "invalid request")
    if f == "max_output_tokens":
        return Verdict("context", False, "reply too long")
    return Verdict("unknown", True, "API error")


@dataclass(frozen=True)
class ApiError:
    uuid: str  # the transcript record's id — how we tell one failure from the next
    ts: str | None
    text: str
    field: str | None
    verdict: Verdict

    def age_s(self, now: float) -> float:
        """Seconds since the error happened (0 if its timestamp can't be read; negative = clock skew)."""
        try:
            return now - datetime.fromisoformat((self.ts or "").replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return 0.0


def _last_conversation_record(path: Path) -> dict | None:
    """The newest user/assistant record in a transcript (the tail only; everything else — system, attachment, queue, snapshot records — is bookkeeping)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read()
    except OSError:
        return None
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # the first line is a fragment
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw or (b'"user"' not in raw and b'"assistant"' not in raw):
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if rec.get("type") in ("user", "assistant"):
            return rec
    return None


def error_of(rec: dict | None) -> ApiError | None:
    """The ApiError a transcript record is, or None if it is not an API-error message."""
    if not rec or rec.get("type") != "assistant" or not rec.get("isApiErrorMessage"):
        return None
    content = (rec.get("message") or {}).get("content") or []
    text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
    field = rec.get("error") if isinstance(rec.get("error"), str) else None
    return ApiError(uuid=str(rec.get("uuid") or rec.get("timestamp") or text[:40]), ts=rec.get("timestamp"), text=text, field=field, verdict=classify(text, field))


def last_error(chat_id: str) -> ApiError | None:
    """The API error a chat is STUCK on: its newest conversation record is an error message (nothing — no reply, no new prompt — came after it).
    None if the chat has no transcript, or has moved on."""
    path = sessions._find_transcript(chat_id)
    if not path:
        return None
    return error_of(_last_conversation_record(path))
