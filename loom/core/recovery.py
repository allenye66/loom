"""Claude's turn died on an API error → tell the user, and nudge the agent back to work when a retry can help (D45).

What actually happens when the API fails: Claude retries on its own (10 times, backed off), then gives up — the turn stops, the agent sits at its prompt, and
the transcript gets an `isApiErrorMessage` record (core/apierr.py). Nothing resumes it; the human types "continue". Left alone, an overnight agent that hit a
dropped connection at 2am is still sitting there at 9am. So loom does what the human would:

  - a STOPPED TURN on a transient error (dropped connection, 529, timeout, "computer went to sleep", server-side rate limiting): wait, then send the agent a short
    tagged "continue" — and if that fails too, back off exponentially (15 s, 30 s, 1 m, 2 m, 4 m, 8 m, 10 m, 10 m ≈ 36 min, ±20 %), then give up and tell you;
  - an error a retry can't fix (usage / weekly / model limit, expired login, unavailable model, conversation too long): no retry — an alert straight away, with what to do;
  - the agent PROCESS exiting mid-turn without a SessionEnd (crash, OOM, kill): resume it and nudge, 3 attempts (10 s, 30 s, 90 s), then tell you.

A retry is only ever sent while the chat is still stuck on the same error and nobody is typing in it; the user continuing, archiving the chat, or "stop" ends it. Signals:
the `StopFailure` / `Stop` / `UserPromptSubmit` hooks (core/events.py → on_event / on_prompt), the pty host reporting an unplanned exit (on_exit), and a startup scan,
so it survives a loom restart (state lives in loom.db). Kill switch: LOOM_AUTORETRY=0 (alerts still fire, nothing is sent).

State per chat — status: retrying (a nudge is scheduled) | nudged (sent; waiting to see whether it worked) | gave_up | blocked (never retried) | stopped (the user said so).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import time

from loom.core import apierr, db, events, inbox, manager, sessions, terminals
from loom.core.config import LOGS_DIR

ENABLED = os.environ.get("LOOM_AUTORETRY", "1").strip().lower() not in ("0", "false", "off", "no")
BASE_S = float(os.environ.get("LOOM_RECOVERY_BASE_S", 15))  # the first retry waits this long; each next one FACTOR times longer …
FACTOR = 2.0
CAP_S = float(os.environ.get("LOOM_RECOVERY_CAP_S", 600))  # … up to this
JITTER = 0.2  # ±: a network outage ends for every chat at once — don't nudge them all in the same second
MAX_ATTEMPTS = int(os.environ.get("LOOM_RECOVERY_MAX", 8))
MAX_UNKNOWN = 3  # an error nobody taught us: retry, but gently
CRASH_DELAYS = (10.0, 30.0, 90.0)
BUSY_DEFER_S = 60.0  # someone is typing in the chat: try again in a minute (not counted as an attempt) …
BUSY_MAX = 10  # … for this many minutes, then leave them to it
MAX_AGE_S = 1800.0  # an error older than this never STARTS an incident: a chat that stopped days ago is abandoned, not stuck — a restart must not wake it
PROBATION_S = 900.0  # after a nudge, how long to wait for the turn to end before we stop watching
STAGGER_S = 3.0  # at least this long between two nudges, whichever chats
TICK_S = 5.0
SETTLE_S = 1.5  # let the transcript record land before reading it after a StopFailure hook
EXIT_GRACE_S = 3.0  # let a SessionEnd hook arrive before deciding a process exit was a crash

LOOM_PREFIX = "[message from loom"
NUDGE_TAG = "[message from loom — automatic retry, not the user]"

_now = time.time
_send = terminals.send_text  # tests replace it
_states: dict[str, dict] = {}
_locks: dict[str, asyncio.Lock] = {}
_last_nudge = 0.0
_started = False


# --- the log: every decision, so "why did it stop overnight?" has an answer (~/.loom/logs/recovery.log, JSON lines, trimmed past 1 MB) ----------
def _log(event: str, chat_id: str, **kw) -> None:
    with contextlib.suppress(Exception):
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        p = LOGS_DIR / "recovery.log"
        if p.exists() and p.stat().st_size > 1_000_000:
            p.write_bytes(p.read_bytes()[-500_000:].split(b"\n", 1)[-1])
        with p.open("a") as f:
            f.write(json.dumps({"ts": round(_now(), 1), "chat": chat_id[:8], "event": event, **{k: (str(v)[: 2000 if k == "payload" else 300] if not isinstance(v, (int, float, bool, type(None))) else v) for k, v in kw.items()}}) + "\n")


# --- persistence ------------------------------------------------------------------------------------------
def _save(chat_id: str) -> None:
    st = _states.get(chat_id)
    if st is None:
        return
    with contextlib.suppress(Exception), db.connect() as con:
        con.execute(
            "INSERT INTO recovery (chat_id, state, updated) VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET state=excluded.state, updated=excluded.updated",
            (chat_id, json.dumps(st), _now()),
        )


def _forget(chat_id: str) -> None:
    _states.pop(chat_id, None)
    with contextlib.suppress(Exception), db.connect() as con:
        con.execute("DELETE FROM recovery WHERE chat_id=?", (chat_id,))


def load() -> None:
    """Read the saved states (a loom restart mid-backoff carries on where it was)."""
    _states.clear()
    with contextlib.suppress(Exception), db.connect() as con:
        for r in con.execute("SELECT chat_id, state FROM recovery").fetchall():
            with contextlib.suppress(ValueError):
                _states[r["chat_id"]] = json.loads(r["state"])


def _lock(chat_id: str) -> asyncio.Lock:
    return _locks.setdefault(chat_id, asyncio.Lock())


# --- policy ---------------------------------------------------------------------------------------------------
def max_for(st: dict) -> int:
    return len(CRASH_DELAYS) if st["kind"] == "crash" else MAX_UNKNOWN if st["kind"] == "unknown" else MAX_ATTEMPTS


def delay_for(st: dict, attempts: int) -> float:
    """Seconds to wait before nudge number `attempts + 1`."""
    if st["kind"] == "crash":
        return CRASH_DELAYS[min(attempts, len(CRASH_DELAYS) - 1)]
    d = min(CAP_S, BASE_S * (FACTOR**attempts))
    return d * (1 + random.uniform(-JITTER, JITTER))


def nudge_text(st: dict) -> str:
    if st["kind"] == "crash":
        body = "Your session was interrupted — the agent process exited unexpectedly — and has been restarted. Please continue from where you left off."
    else:
        body = f"Your last turn was cut off by an API error ({st['label']}) — a temporary failure, not something you did. Please continue from where you left off."
    return f"{NUDGE_TAG}\n{body}"


def _dur(s: float) -> str:
    return f"{int(s)}s" if s < 90 else f"{round(s / 60)} min" if s < 5400 else f"{s / 3600:.1f} h"


# --- the user-facing side ---------------------------------------------------------------------------------------
def public(chat_id: str) -> dict | None:
    """What the dashboard shows for a chat (None = nothing to show)."""
    st = _states.get(chat_id)
    if not st or st["status"] == "stopped":
        return None
    nxt = st.get("next_at")
    return {
        "status": st["status"], "kind": st["kind"], "label": st["label"], "text": st.get("text", ""), "attempts": st["attempts"], "max": max_for(st),
        "next_in": max(0.0, nxt - _now()) if nxt else None, "reset": st.get("reset"), "advice": st.get("advice", ""), "since": st["first_at"],
        "can_retry": st["status"] in ("gave_up", "retrying", "blocked") and st["kind"] != "usage",
    }


def snapshot() -> dict[str, dict]:
    return {cid: p for cid in list(_states) if (p := public(cid))}


def _alert(chat_id: str, st: dict) -> None:
    if st["status"] == "blocked":
        reset = f" (resets {st['reset']})" if st.get("reset") else ""
        text = f"Claude stopped: {st['label']}{reset}. {st.get('advice', '')}".strip()
        retry = st["kind"] != "usage"  # a usage limit resets on its own; after /login or /model a manual retry is exactly right
    elif st["kind"] == "crash":
        text = f"The agent process exited unexpectedly while it was working, and {st['attempts']} automatic restart{'s' if st['attempts'] != 1 else ''} didn't hold. Open the chat to look, or retry."
        retry = True
    elif not ENABLED:
        text = f"Claude stopped on an API error ({st['label']}). Automatic retry is off (LOOM_AUTORETRY=0) — open the chat and tell it to continue, or retry."
        retry = True
    else:
        text = (f"Claude stopped on an API error ({st['label']}) and {st['attempts']} automatic retr{'ies' if st['attempts'] != 1 else 'y'} over {_dur(_now() - st['first_at'])} "
                f"didn't get it going again. Open the chat to see it, or retry now.")
        retry = True
    with contextlib.suppress(Exception):
        inbox.push(chat_id, text, kind="alert", meta={"retry": retry})
    st["alerted"] = True


def _resolve(chat_id: str, why: str) -> None:
    """The incident is over — Claude carried on, the user took over, the chat is gone. Drops the state and closes its alerts."""
    if chat_id in _states:
        _log("resolved", chat_id, why=why, attempts=_states[chat_id].get("attempts"), kind=_states[chat_id].get("kind"))
        _forget(chat_id)
        with contextlib.suppress(Exception):
            inbox.clear_alerts(chat_id, why.replace(" ", "-")[:30])


# --- incidents --------------------------------------------------------------------------------------------------
def _begin(chat_id: str, err: apierr.ApiError) -> None:
    v = err.verdict
    now = _now()
    st = {"status": "blocked", "kind": v.kind, "label": v.label, "text": err.text[:300], "err_uuid": err.uuid, "first_at": now, "attempts": 0, "next_at": None,
          "deferred": 0, "reset": v.reset, "advice": v.advice, "alerted": False}
    if v.retry:
        if ENABLED:
            st.update(status="retrying", next_at=now + delay_for(st, 0))
        else:
            st["status"] = "gave_up"
    _states[chat_id] = st
    _log("incident", chat_id, kind=v.kind, label=v.label, status=st["status"], text=err.text, field=err.field, first_retry_in=(st["next_at"] - now) if st["next_at"] else None)
    if st["status"] != "retrying":
        _alert(chat_id, st)  # nothing to wait for: say so now
    _save(chat_id)


def _after_failure(chat_id: str, st: dict) -> None:
    """A nudge didn't work (the chat hit an error again): schedule the next one, or give up."""
    if st.get("manual"):
        st.update(status="gave_up", next_at=None, manual=False)  # a retry the user asked for: no new schedule, and the alert is still open
    elif st["attempts"] >= max_for(st):
        st.update(status="gave_up", next_at=None)
        _log("gave_up", chat_id, attempts=st["attempts"], kind=st["kind"], label=st["label"])
        _alert(chat_id, st)
    else:
        st.update(status="retrying", next_at=_now() + delay_for(st, st["attempts"]))
        _log("failed_again", chat_id, attempts=st["attempts"], next_retry_in=st["next_at"] - _now(), label=st["label"])


async def observe(chat_id: str, *, settle: float = 0.0, tries: int = 1) -> None:
    """Look at where the chat's transcript ended and reconcile: a new failure starts (or advances) an incident; being past the error ends it."""
    loop = asyncio.get_running_loop()
    err = None
    for i in range(max(1, tries)):
        if settle:
            await asyncio.sleep(settle)
        err = await loop.run_in_executor(None, apierr.last_error, chat_id)
        if err is not None:
            break
    async with _lock(chat_id):
        st = _states.get(chat_id)
        if err is None:
            if st and st["status"] in ("retrying", "blocked", "gave_up") and st["kind"] != "crash":
                _resolve(chat_id, "moved on")  # the chat is past the error: the user carried on, or Claude did
            return
        if st and st.get("err_uuid") == err.uuid:
            return  # this very failure is already being handled
        if st is None and err.age_s(_now()) > MAX_AGE_S:
            return  # (only a NEW incident needs to be fresh: one already under way legitimately outlives this)
        if st is None or st["status"] in ("blocked", "gave_up", "stopped") or st["kind"] == "crash":
            _begin(chat_id, err)  # (a "stopped" incident is the one the user opted out of — a different failure is a new incident)
            return
        # an incident in progress and a NEW failure: the nudge didn't take (or something else went wrong meanwhile)
        v = err.verdict
        st.update(err_uuid=err.uuid, label=v.label, text=err.text[:300])
        if not v.retry:  # it turned into something a retry can't fix (e.g. a nudge ran into the usage limit)
            st.update(status="blocked", kind=v.kind, next_at=None, reset=v.reset, advice=v.advice)
            _alert(chat_id, st)
        else:
            st["kind"] = v.kind if v.kind in ("transient", "unknown") else st["kind"]
            if st["status"] == "nudged":
                _after_failure(chat_id, st)
            else:  # retrying: a fresh failure before we nudged — keep the schedule, just track the new one
                st["next_at"] = st.get("next_at") or _now() + delay_for(st, st["attempts"])
        _save(chat_id)


async def on_event(chat_id: str, event: str, payload: dict | None = None) -> None:
    """A lifecycle hook (core/events.py). StopFailure = the turn ended on an API error; Stop = it ended normally — for a chat we've nudged, that means it worked."""
    try:
        if event in ("StopFailure", "Stop"):
            _log("hook", chat_id, hook=event, payload=json.dumps(payload or {}, default=str))
        if event == "StopFailure":
            await observe(chat_id, settle=SETTLE_S, tries=3)
        elif event == "Stop":
            st = _states.get(chat_id)
            if st and st["status"] == "nudged":
                async with _lock(chat_id):
                    if _states.get(chat_id) is st:
                        _resolve(chat_id, "recovered")
            elif ENABLED:
                await observe(chat_id, settle=1.0)  # a build without StopFailure ends an errored turn with a plain Stop: the transcript tells
    except Exception:  # noqa: BLE001 — a hook must never raise into the request that carried it
        pass


def on_prompt(chat_id: str, prompt: str) -> None:
    """UserPromptSubmit: anything but our own nudge is the user (or a peer) taking over — stop retrying."""
    if (prompt or "").lstrip().startswith(LOOM_PREFIX):
        return
    st = _states.get(chat_id)
    if st:
        _resolve(chat_id, "you continued")


async def on_exit(chat_id: str, cwd: str | None = None) -> None:
    """The pty host lost the agent's process (not a close or a restart — those detach first). A crash if it was mid-turn and never said goodbye."""
    if not ENABLED:
        return
    try:
        await asyncio.sleep(EXIT_GRACE_S)  # a SessionEnd hook may still be on its way: that's a normal exit
        turn = (events.turn_states().get(chat_id) or {}).get("turn")
        ov = sessions.get_overlay(chat_id)
        if turn != "running" or ov.get("archived") or ov.get("deleted"):
            return
        async with _lock(chat_id):
            st = _states.get(chat_id)
            now = _now()
            if st is None:
                _log("crash", chat_id, turn=turn)
                _states[chat_id] = {"status": "retrying", "kind": "crash", "label": "agent process exited", "text": "the agent process exited mid-turn", "err_uuid": None,
                                    "first_at": now, "attempts": 0, "next_at": now + CRASH_DELAYS[0], "deferred": 0, "reset": None, "advice": "", "alerted": False}
            elif st["kind"] == "crash" and st["status"] in ("nudged", "retrying"):
                st["status"] = "nudged"
                _after_failure(chat_id, st)  # the restart we gave it died again
            else:
                return  # an API-error incident is already being handled
            _save(chat_id)
    except Exception:  # noqa: BLE001
        pass


# --- acting -----------------------------------------------------------------------------------------------------
def _cwd(chat_id: str) -> str | None:
    task = manager.task_for_chat(chat_id)
    if task and task.worktree_path:
        return task.worktree_path
    chat = sessions.get_chat(chat_id)
    return chat.get("cwd") if chat else None


async def _attempt(chat_id: str, *, manual: bool = False) -> str:
    """Send one nudge, if the chat is still stuck and nobody is in it. Returns what happened (for the manual button and the tests)."""
    global _last_nudge
    loop = asyncio.get_running_loop()
    async with _lock(chat_id):
        st = _states.get(chat_id)
        if not st:
            return "no incident"
        if st["status"] != "retrying" and not manual:
            return "not due"
        ov = sessions.get_overlay(chat_id)
        if ov.get("archived") or ov.get("deleted"):
            _resolve(chat_id, "chat archived")
            return "archived"
        if st["kind"] != "crash":
            err = await loop.run_in_executor(None, apierr.last_error, chat_id)
            if err is None or err.uuid != st["err_uuid"]:
                if err is None:
                    _resolve(chat_id, "moved on")
                return "moved on"
        wait = _last_nudge + STAGGER_S - _now()
        if wait > 0:
            await asyncio.sleep(wait)
        cwd = await loop.run_in_executor(None, _cwd, chat_id)
        try:
            await _send(chat_id, cwd, nudge_text(st))
        except terminals.ComposerBusy as e:
            st["deferred"] = st.get("deferred", 0) + 1
            if st["deferred"] > BUSY_MAX and not manual:
                _resolve(chat_id, "someone is in the chat")
                return "busy: giving up on retrying"
            st["next_at"] = _now() + BUSY_DEFER_S
            _save(chat_id)
            if manual:
                raise
            return f"busy: {e}"
        except Exception:  # noqa: BLE001 — couldn't launch/type: counts as a failed attempt
            st["attempts"] += 1
            st["status"] = "nudged"
            _after_failure(chat_id, st)
            _save(chat_id)
            return "send failed"
        _last_nudge = _now()
        st.update(attempts=st["attempts"] + 1, status="nudged", last_nudge_at=_last_nudge, next_at=None, probation_until=_last_nudge + PROBATION_S, deferred=0)
        _log("nudge", chat_id, attempt=st["attempts"], of=max_for(st), kind=st["kind"], manual=bool(manual))
        st["manual"] = bool(manual)
        _save(chat_id)
        return "nudged"


async def retry_now(chat_id: str) -> str:
    """The user's "retry now": nudge immediately, whatever the schedule (works from gave_up and from a never-retried block, e.g. after switching model)."""
    if chat_id not in _states:
        await observe(chat_id)
    st = _states.get(chat_id)
    if not st:
        raise ValueError("this chat isn't stopped on an error loom knows about")
    prev = st["status"]
    st["status"] = "retrying"
    try:
        return await _attempt(chat_id, manual=True)
    except Exception:
        st = _states.get(chat_id)
        if st and st["status"] == "retrying" and prev != "retrying":
            st.update(status=prev, next_at=None)  # the attempt didn't happen (e.g. the composer is busy): leave the incident as it was
            _save(chat_id)
        raise


def stop(chat_id: str) -> None:
    """The user's "stop retrying" for this incident."""
    st = _states.get(chat_id)
    if st:
        st.update(status="stopped", next_at=None)
        _save(chat_id)
        with contextlib.suppress(Exception):
            inbox.clear_alerts(chat_id, "stopped")


async def tick() -> None:
    now = _now()
    due = 0
    for chat_id, st in list(_states.items()):
        if st["status"] == "retrying" and st.get("next_at") and st["next_at"] <= now and due < 2:
            due += 1
            with contextlib.suppress(Exception):
                await _attempt(chat_id)
        elif st["status"] == "nudged" and now > st.get("probation_until", now + 1):
            _resolve(chat_id, "probation over")  # the nudged turn is running (or finished without a hook): we're done watching


async def scan() -> None:
    """At startup: chats that are sitting at a turn end might be sitting on an error (it happened while loom was down)."""
    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(None, lambda: terminals.list_active(detached=True))
    n = 0
    for r in rows:
        if r.get("turn") == "waiting" and r["chat_id"] not in _states and n < 80:
            n += 1
            with contextlib.suppress(Exception):
                await observe(r["chat_id"])


async def _loop() -> None:
    await asyncio.sleep(2)
    with contextlib.suppress(Exception):
        await scan()
    while True:
        with contextlib.suppress(Exception):
            await tick()
        await asyncio.sleep(TICK_S)


def start() -> asyncio.Task:
    """Called once from the app's lifespan: load saved states, listen for unplanned exits, and run the scheduler."""
    global _started
    load()
    if on_exit not in terminals.exit_hooks:
        terminals.exit_hooks.append(on_exit)
    _started = True
    return asyncio.create_task(_loop())
