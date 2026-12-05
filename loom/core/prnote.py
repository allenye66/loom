"""Tell an agent the GitHub status of its own PRs (D40), so it doesn't poll `gh` for what loom already has.

loom syncs PR status from GitHub anyway (the dashboard's PR chips, the radar, the scout — all through `github.pr_status`, cached). Agents didn't know,
so they ran `gh pr view|checks|status` themselves, over and over. Now they're told, three ways:
  - the harness note says loom has it (core/runtime.py) and names `loom pr status`;
  - `loom pr status` answers instantly from the same cache (`live_statuses`, behind GET /api/prs/status);
  - when a status CHANGES (checks fail / pass, a review lands, it merges, a conflict appears) the new state is attached to the agent's next message
    (`note`, called from core/workspace.prompt_context) — once per change, nothing when nothing changed.
A hook must never wait on `gh`, so `note` only PEEKS at the cache and, when an entry is old or missing, refreshes it in the background for next time.
"""

from __future__ import annotations

import json
import time

from loom.core import db, github, prlink, sessions

REFRESH_AFTER_S = 90.0  # a peeked status older than this is refreshed in the background (pr_status's own TTL is 60 s)
MAX_LINES = 6
_REVIEW = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested", "REVIEW_REQUIRED": "review required"}
_OPEN = ("open",)


def _names(xs: list[str], n: int = 4) -> str:
    return ", ".join(xs[:n]) + (f" (+{len(xs) - n} more)" if len(xs) > n else "")


def describe(st: dict, *, with_age: bool = False) -> str | None:
    """One line about a PR — "#2353 "title" — checks failing: unit-tests, lint · changes requested". None if its status isn't known."""
    status = st.get("status")
    if not status or status == "unknown":
        return None
    title = (st.get("title") or "").strip()
    head = f"#{st.get('number')}" + (f' "{title[:70]}"' if title else "")
    review = _REVIEW.get(st.get("review") or "")
    failing, pending = st.get("failing") or [], st.get("pending") or []
    if status == "merged":
        body = "merged"
    elif status == "closed":
        body = "closed without merging"
    elif status == "error":
        probs = []
        if failing:
            probs.append(f"checks failing: {_names(failing)}")
        elif st.get("checks") == "fail":
            probs.append("checks failing")
        if st.get("mergeable") == "CONFLICTING":
            probs.append(f"merge conflict with {st.get('base_branch') or 'its base branch'}")
        body = " · ".join(probs) or "needs attention (conflicts or failing checks)"
    elif status == "ready":
        body = "ready to merge (checks passing)"
    elif status == "passing":
        body = "checks passing, not mergeable yet (needs review or is behind its base)"
    elif status == "running":
        body = "checks running" + (f": {_names(pending)}" if pending else "")
    elif status == "draft":
        body = "draft" + (f" · checks failing: {_names(failing)}" if failing else "")
    else:  # unmerged: open, no checks reported
        body = "open, no checks reported"
    if review and st.get("state") in _OPEN:
        body += f" · {review}"
    line = f"{head} — {body}"
    if with_age and st.get("checked_at"):
        age = max(0, int(time.time() - st["checked_at"]))
        line += f"  (synced {age}s ago)" if age < 120 else f"  (synced {age // 60} min ago)"
    return line


def _signature(st: dict) -> str:
    """What changing means: the coarse status, the review decision, and which checks fail. A PR going running → running isn't news."""
    return f"{st.get('status')}|{st.get('review') or ''}|{','.join(st.get('failing') or [])}"


# --- the chat's PRs ---------------------------------------------------------------------------------
def _chat_keys(chat_id: str, *, cached_only: bool) -> list[str]:
    raw = sessions.get_chat(chat_id) or {}
    return list(prlink.chat_pr_keys(raw, sessions.get_overlay(chat_id), cached_only=cached_only))


def live_statuses(chat_id: str | None, refs: list[str] | None = None, default_repo: str | None = None) -> list[dict]:
    """Statuses for the given PR refs (URL / owner/repo#n / n), else for the chat's own PRs — through the shared cache (a fresh `gh` call only when
    the entry is older than pr_status's TTL). Each carries `text` (describe()) and `source`. Never raises."""
    keys: list[tuple[str, str]] = []
    bad: list[dict] = []
    if refs:
        for r in refs:
            try:
                repo, n = github.parse_pr_ref(r, default_repo)
                keys.append((f"{repo}#{n}", "ref"))
            except ValueError as e:
                bad.append({"number": None, "repo": None, "status": "unknown", "source": "ref", "text": f"{r!r} — {e}"})
    elif chat_id:
        raw = sessions.get_chat(chat_id) or {}
        keys = [(k, src) for k, src in prlink.chat_pr_keys(raw, sessions.get_overlay(chat_id), default_repo).items()]
    out = []
    for key, source in keys:
        repo, _, n = key.rpartition("#")
        st = github.pr_status(repo, int(n))
        out.append({**st, "source": source, "text": describe(st, with_age=True) or f"#{n} — status unavailable (is `gh` signed in?)"})
    out.sort(key=lambda s: (s.get("repo") or "", int(s.get("number") or 0)))
    return out + bad


# --- the per-message note ---------------------------------------------------------------------------
def _load(key: str) -> dict | None:
    try:
        with db.connect() as con:
            r = con.execute("SELECT ws_hash FROM ctx_state WHERE key = ?", (key,)).fetchone()
        return json.loads(r["ws_hash"]) if r else None
    except Exception:  # noqa: BLE001
        return None


def _save(key: str, sigs: dict) -> None:
    with db.connect() as con:
        con.execute(
            "INSERT INTO ctx_state (key, ws_hash, updated) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET ws_hash = excluded.ws_hash, updated = excluded.updated",
            (key, json.dumps(sigs), time.time()),
        )


def note(chat_id: str, session_id: str | None = None) -> str:
    """The PR-status note to attach to this chat's next message — "" when there's nothing new. Never calls `gh` (peeks the cache; refreshes old or
    missing entries in the background). Told once per CHANGE per agent session: a new session (a restart) hears the current state again."""
    try:
        keys = _chat_keys(chat_id, cached_only=True)
        if not keys:
            return ""
        cur: dict[str, dict] = {}
        stale: list[str] = []
        now = time.time()
        for k in keys:
            repo, _, n = k.rpartition("#")
            st = github.peek(repo, int(n))
            if st is None:
                stale.append(k)  # never fetched here yet: it arrives with a later message
                continue
            cur[k] = st
            if st.get("state") in _OPEN and now - (st.get("checked_at") or 0) > REFRESH_AFTER_S:
                stale.append(k)
        if stale:
            github.refresh_soon(stale)
        if not cur:
            return ""
        sigs = {k: _signature(st) for k, st in cur.items()}
        skey = f"{chat_id}:{session_id or '-'}:prs"
        prev = _load(skey)
        if prev is not None and all(prev.get(k) == s for k, s in sigs.items()):
            return ""
        lines: list[str] = []
        for k, st in cur.items():
            live = st.get("state") in _OPEN
            news = prev is not None and prev.get(k) != sigs[k]  # a PR that just merged / closed is mentioned once, never again
            if live or news:
                d = describe(st)
                if d:
                    lines.append(d)
        _save(skey, {**(prev or {}), **sigs})
        if not lines:
            return ""
        more = f"\n  (+{len(lines) - MAX_LINES} more — `loom pr status`)" if len(lines) > MAX_LINES else ""
        return (
            "PR status — loom already tracks your chat's PRs on GitHub (a change is attached to your next message), so you don't need "
            "`gh pr view|checks|status` for this; `loom pr status` shows it any time:\n" + "\n".join(f"  - {x}" for x in lines[:MAX_LINES]) + more
        )
    except Exception:  # noqa: BLE001 — a status hint must never break a prompt
        return ""
