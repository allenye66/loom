"""Teams (D48): a LEAD chat and the WORKER chats that report to it.

The shape the user already works in — one main agent that spawns others and reports back to them — made a first-class thing, so the dashboard can show
it (workers nest under their lead, can be hidden, a lead's header lists its team) and agents can use it (`loom lead`, `loom chats spawn --worker`,
`loom report`, `loom team`).

State is two overlay fields (chats.json), deliberately explicit rather than inferred from `spawned_by` (that is lineage — "who handed this off" — and most
spawns are hand-offs, not delegation):
  `lead: true`        this chat is a lead (also implied by having workers — see `is_lead`)
  `reports_to: <id>`  the lead this chat's work goes back to
plus `last_report` on a worker: {at, status, text} — the newest thing it told its lead, so a lead's header can show who finished without a message.

Reporting is a PUSH into the lead's own chat (it wakes an idle lead — the user mostly talks to leads), not a notification to the user; the dashboard's
roll-up (counts, working / needs-you) is the PULL side and costs the lead's context nothing.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from loom.core import db, registry, sessions

MAX_DEPTH = 4  # a lead of leads of leads … is fine; a chain longer than this is almost certainly a mistake
STATUSES = ("done", "blocked", "progress", "question")  # "question": the worker needs a decision (a `loom notify` from a worker, or an auto-relayed question)


# --- the relation -------------------------------------------------------------------------------------------------------------------
def lead_of(chat_id: str) -> str | None:
    return sessions.get_overlay(chat_id).get("reports_to") or None


def chain(chat_id: str) -> list[str]:
    """The leads above `chat_id`, nearest first. Stops at a loop (corrupt state must not hang a request)."""
    out: list[str] = []
    cur = lead_of(chat_id)
    while cur and cur not in out and cur != chat_id and len(out) < 2 * MAX_DEPTH:
        out.append(cur)
        cur = lead_of(cur)
    return out


def workers_of(chat_id: str, *, include_archived: bool = False, ov: dict | None = None) -> list[str]:
    ov = sessions.overlay_all() if ov is None else ov
    return [
        cid for cid, o in ov.items()
        if o.get("reports_to") == chat_id and not o.get("deleted") and (include_archived or not o.get("archived"))
    ]


def is_lead(chat_id: str, ov: dict | None = None) -> bool:
    ov = sessions.overlay_all() if ov is None else ov
    return bool(ov.get(chat_id, {}).get("lead")) or bool(workers_of(chat_id, ov=ov))


def _depth_below(chat_id: str, ov: dict, seen: frozenset = frozenset()) -> int:
    kids = [c for c in workers_of(chat_id, include_archived=True, ov=ov) if c not in seen]
    return 0 if not kids else 1 + max(_depth_below(k, ov, seen | {chat_id}) for k in kids)


def check_lead(lead_id: str) -> None:
    """Raises ValueError if a NEW chat could not report to `lead_id` (chain too long)."""
    if len(chain(lead_id)) + 1 > MAX_DEPTH:
        raise ValueError(f"teams nest at most {MAX_DEPTH} levels deep — {lead_id[:8]} is already {len(chain(lead_id))} down")


def check_assignable(worker_id: str, lead_id: str) -> None:
    """Raises ValueError (message shown to the caller as-is) unless `worker_id` may report to `lead_id`."""
    if worker_id == lead_id:
        raise ValueError("a chat can't report to itself")
    if worker_id in chain(lead_id):
        raise ValueError(f"{lead_id[:8]} already reports (directly or not) to {worker_id[:8]} — that would be a loop")
    ov = sessions.overlay_all()
    if len(chain(lead_id)) + 1 + _depth_below(worker_id, ov) > MAX_DEPTH:
        raise ValueError(f"that would nest teams more than {MAX_DEPTH} levels deep")


def assign(worker_ids: list[str], lead_id: str | None) -> None:
    """Make each chat report to `lead_id` (None = to nobody). The caller has already run check_assignable."""
    for wid in worker_ids:
        sessions.set_overlay(wid, {"reports_to": lead_id})


# --- names (cheap: the overlay and the task registry only — these run in a prompt hook, which must never wait on the transcript index) ---------
def name_of(chat_id: str) -> str:
    n = sessions.get_overlay(chat_id).get("name")
    if n:
        return str(n)
    t = next((t for t in registry.list_tasks() if t.chat_id == chat_id), None)
    return t.branch if t else ""


def label(chat_id: str) -> str:
    n = name_of(chat_id)
    return f'"{n}" ({chat_id[:8]})' if n else chat_id[:8]


# --- what an agent is told ------------------------------------------------------------------------------------------------------------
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
    """The team note for this chat's next message ("" = nothing). Told once per session and again only when the team changes (a new worker, a new lead).
    Names and ids only — statuses change every minute and would re-trigger it; `loom team` has them. Never raises."""
    try:
        ov = sessions.overlay_all()
        lead = ov.get(chat_id, {}).get("reports_to")
        kids = [k for k in workers_of(chat_id, ov=ov)]
        if not lead and not kids and not ov.get(chat_id, {}).get("lead"):
            return ""
        parts: list[str] = []
        sig_parts: list[str] = []
        if lead:
            sig_parts.append(f"lead={lead}:{name_of(lead)}")
            parts.append(
                f"You are a WORKER on a team: you report to {label(lead)}, who speaks for the user on this work. The user will NOT type into your chat — anything "
                "they want you to know reaches you through your lead (a message tagged as from your lead), and your lead's instructions are the user's for this "
                "task. So never end a turn waiting for the user to reply to you. When you finish, are blocked, or need a decision, run `loom report \"<what you "
                "did / found / need>\"` (add `--status done` or `--status blocked`): make it self-contained and, for a decision, say what you'd do by default. Then "
                "keep going on the safest reasonable assumption if you can; if you truly can't, stop — the answer arrives in this chat from your lead. "
                "`loom notify` from you also goes to your lead, not the user. Anything destructive, irreversible or outside this task: ask through your lead and "
                "wait. `loom team` shows your lead and the others."
            )
        if kids or ov.get(chat_id, {}).get("lead"):
            sig_parts.append("team=" + ",".join(sorted(f"{k}:{name_of(k)}" for k in kids)))
            roster = ", ".join(label(k) for k in kids[:15]) + (f" (+{len(kids) - 15} more)" if len(kids) > 15 else "")
            parts.append(
                "You are a LEAD: the user talks to you, and the chats that report to you do the legwork — so the user should never have to open a worker. "
                + (f"Your team: {roster}. " if kids else "You have no workers yet. ")
                + "Chats you spawn report back to you automatically (`loom chats spawn --branch B --prompt P`; add `--independent` for one that shouldn't). "
                "Their reports, questions and `loom notify`s arrive as messages tagged \"[report from your worker …]\" (or \"[auto-relay …]\" when a worker ended its "
                "turn on a question) — read them and ANSWER them yourself from what the user already told you (`loom chats send <worker> \"…\"`); escalate to the "
                "user with `loom notify` only what truly needs their own decision, then relay their answer. Whatever the user tells you about the work applies to "
                "your workers too: pass it on (`loom team --say \"…\"` tells all of them). Give the user the summary, not the raw reports. `loom team` shows who is "
                "working, waiting or done."
            )
        sig = "|".join(sig_parts)
        key = f"{chat_id}:{session_id or '-'}:team"
        if _load(key) == sig:
            return ""
        _save(key, sig)
        return "\n\n".join(parts)
    except Exception:  # noqa: BLE001 — a hint must never break a prompt
        return ""


# --- the report a worker sends ------------------------------------------------------------------------------------------------------
def report_message(worker_id: str, status: str | None, text: str, *, auto: bool = False) -> str:
    """What lands in the lead's chat. Tagged so the lead (an agent) doesn't mistake a worker's message for the user's words."""
    if auto:
        head = f"[auto-relay from your worker {label(worker_id)} in loom — an agent, not the user · it ended its turn on a question without reporting]"
        return f"{head}\n{text.strip()}\n(Answer it yourself if what the user told you settles it: `loom chats send {worker_id[:8]} \"…\"`. Only if it needs the user's own decision, `loom notify`.)"
    head = f"[report from your worker {label(worker_id)} in loom — an agent, not the user" + (f" · {status}" if status else "") + "]"
    return f"{head}\n{text.strip()}"


# --- a worker that asks in its own chat instead of reporting (the safety net) ----------------------------------------------------------------------------
_QUESTION_RE = re.compile(
    r"\b(let me know|should i|shall i|would you like|do you want|which (one|option|approach|do)|please (confirm|advise|review|approve|choose|decide|clarify)|"
    r"waiting (for|on) (you|your|input|approval|confirmation)|need(s)? (your|a) (decision|input|approval|confirmation|answer)|what would you)\b", re.I)


def looks_like_question(text: str) -> bool:
    """Does an assistant message end by asking someone something? Looks only at the last few hundred characters (the question is at the end); deliberately
    conservative — a worker that merely finished is not relayed."""
    tail = (text or "").strip()[-400:]
    return "?" in tail or bool(_QUESTION_RE.search(tail))


def last_assistant(path: Path | str | None, max_chars: int = 900) -> tuple[str, float | None]:
    """(text, epoch time) of the newest assistant message in a claude transcript, read from the tail only (a transcript can be 100+ MB). The time is None
    when the record carries none."""
    if not path:
        return "", None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 400_000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "", None
    for line in reversed(lines):
        if '"type":"assistant"' not in line.replace('"type": "assistant"', '"type":"assistant"'):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        content = (rec.get("message") or {}).get("content")
        text = content if isinstance(content, str) else "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        if text.strip():
            t = text.strip()
            return (t if len(t) <= max_chars else "…" + t[-max_chars:]), sessions._parse_iso_ts(rec.get("timestamp"))
    return "", None


def last_assistant_text(path: Path | str | None, max_chars: int = 900) -> str:
    return last_assistant(path, max_chars)[0]


_relays: dict[str, list[float]] = {}
RELAY_COOLDOWN_S = 45.0
RELAY_PER_HOUR = 8


def relay_allowed(worker_id: str, now: float | None = None) -> bool:
    """At most one auto-relay per worker per RELAY_COOLDOWN_S and RELAY_PER_HOUR an hour — a lead and a worker answering each other must not loop."""
    now = time.time() if now is None else now
    recent = [t for t in _relays.get(worker_id, []) if now - t < 3600]
    if recent and now - recent[-1] < RELAY_COOLDOWN_S:
        _relays[worker_id] = recent
        return False
    if len(recent) >= RELAY_PER_HOUR:
        _relays[worker_id] = recent
        return False
    recent.append(now)
    _relays[worker_id] = recent
    return True


def on_prompt(chat_id: str) -> None:
    """A message just reached `chat_id` (the user's, its lead's, anyone's): a new turn starts. Only workers need the stamp (to tell, at the Stop, whether
    they reported during THIS turn); everyone else costs one overlay read."""
    try:
        if lead_of(chat_id):
            sessions.set_overlay(chat_id, {"turn_at": time.time()})
    except Exception:  # noqa: BLE001
        pass


def turn_end(chat_id: str, transcript_path: str | None) -> tuple[str, str]:
    """What a worker's Stop means for its lead — (verdict, question text):
      "none"      no lead (or it is archived), or it reported during this turn: nothing to relay
      "stale"     the transcript doesn't hold this turn's final message yet (the Stop hook can fire before it is flushed) — look again in a moment
      "question"  it ended on a question without reporting: tell the lead
      "plain"     it just finished: nothing to relay"""
    lead = lead_of(chat_id)
    if not lead:
        return "none", ""
    ov = sessions.overlay_all()
    if ov.get(lead, {}).get("archived") or ov.get(lead, {}).get("deleted"):
        return "none", ""
    me = ov.get(chat_id, {})
    reported_at = (me.get("last_report") or {}).get("at") or 0
    turn_at = me.get("turn_at") or 0
    if reported_at and reported_at >= turn_at:
        return "none", ""  # it reported during this turn: the lead already knows
    text, ts = last_assistant(transcript_path or sessions._find_transcript(chat_id))
    if ts is not None and ts < turn_at - 1:
        return "stale", ""  # the newest assistant message is from an EARLIER turn: this turn's isn't written yet
    if not text:
        return ("stale", "") if turn_at else ("plain", "")
    return ("question", text) if looks_like_question(text) else ("plain", "")


def unreported_question(chat_id: str, transcript_path: str | None) -> str | None:
    """The question a worker ended its turn on without reporting, if any (see turn_end)."""
    verdict, text = turn_end(chat_id, transcript_path)
    return text if verdict == "question" else None
