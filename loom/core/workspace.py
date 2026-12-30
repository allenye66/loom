"""What a chat is told about its loom workspace — delivered per message, only when it matters.

Claude chats run a `UserPromptSubmit` hook (core/agents.py `_claude_settings`) that POSTs the
submitted prompt to `/api/chats/{id}/prompt-context`; whatever this module returns is added to
the agent's context for that turn, and an empty string adds nothing. So a chat that has nothing
new costs **zero tokens**, and nothing stale is baked into a system prompt. It returns, at most:

1. a **workspace block** — which category the chat is in and who else is in it — the first time
   (per Claude session), and again only when that roster/name changes;
2. the **unread board posts** for the chat's category (and marks them read, since they're now in
   its context);
3. **resolved @mentions** — `@some-chat` in the user's message → which chat that is and how to
   reach it. Only real chats resolve, so claude's own `@file` mentions pass through untouched.
4. **pasted quotes** (any chat, D44) — text the user copied from another loom chat and pasted into
   this message → which chat and turn it came from and what was around it (core/quotes.py).

Chats outside any category get (1) and (2) never; they only get (3) if they use an `@`.
"""

from __future__ import annotations

import contextlib
import hashlib
import time

from loom.core import board, categories, db, inbox, manager, prnote, qapins, quotes, radar, sessions, setupnote, teams
from loom.core.mentions import mention_tokens, resolve_token, slugify

MAX_SIBLINGS = 12
MAX_DIGEST_POSTS = 8
MAX_POST_PREVIEW = 600


def title_of(c: dict) -> str:
    return (c.get("name") or c.get("display_title") or c["id"][:8]).strip()


def chat_label(sid: str) -> str:
    """A display name for a chat id without building the whole chat list (used when posting)."""
    ov = sessions.get_overlay(sid)
    if ov.get("name"):
        return ov["name"]
    chat = sessions.get_chat(sid) or {}
    if chat.get("title"):
        return chat["title"]
    task = None
    try:
        task = manager.task_for_chat(sid)
    except Exception:  # noqa: BLE001
        pass
    return (task.branch if task else None) or sid[:8]


def _ago(ts: float) -> str:
    d = max(0, time.time() - ts)
    for unit, sec in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= sec:
            return f"{int(d // sec)}{unit} ago"
    return "just now"


def loom_chats(state: dict | None = None, *, include_archived: bool = False) -> list[dict]:
    """loom's task chats (what the sidebar shows) with their category id attached."""
    state = state or categories.get_state()
    rows = sessions.list_chats(scope="all", tab="all" if include_archived else "active")
    out = []
    for c in rows:
        if not c.get("task"):
            continue
        out.append({**c, "category": state["assign"].get(c["id"])})
    return out


def siblings_of(chat_id: str, cat_id: str, chats: list[dict]) -> list[dict]:
    return [c for c in chats if c.get("category") == cat_id and c["id"] != chat_id and not c.get("archived")]


def workspace_info(chat_id: str) -> dict | None:
    """For `loom whoami`: the chat's category, its siblings, and its board's state. None if the
    chat isn't in a category."""
    state = categories.get_state()
    cat = categories.category_of(chat_id, state)
    if not cat:
        return None
    sibs = siblings_of(chat_id, cat["id"], loom_chats(state))
    s = board.summary(cat["id"], chat_id)
    return {
        "category": {"id": cat["id"], "name": cat["name"], "repo": cat.get("repo")},
        "siblings": [{"id": c["id"], "name": title_of(c), "branch": c.get("branch"), "agent": c.get("agent")} for c in sibs],
        "board": {"enabled": s["enabled"], "posts": s["count"], "unread": s.get("unread", 0), "last_seq": s["last_seq"]},
    }


# --- the three pieces of prompt context ------------------------------------------------------
def _workspace_block(me_name: str, chat_id: str, cat: dict, sibs: list[dict], board_on: bool, newly: bool) -> str:
    shown = sibs[:MAX_SIBLINGS]
    roster = "; ".join(f"{title_of(c)} ({c['id'][:8]})" for c in shown) or "no one else yet"
    more = f" (+{len(sibs) - len(shown)} more)" if len(sibs) > len(shown) else ""
    head = (
        f'You are "{me_name}" (chat {chat_id[:8]}) in loom category "{cat["name"]}"'
        f'{" · project " + cat["repo"] if cat.get("repo") else ""}. Others here: {roster}{more}.\n'
    )
    mentions = "The user may @mention chats in a message; resolved mentions are listed with it."
    if board_on:
        return head + (
            ("This category's shared message board is now ON (it was off). " if newly else "This category has a shared message board. ")
            + "`loom board read|post|wait` — post findings, decisions and handoffs there; unread posts are attached to your next "
            "user message. Tag a chat with `@chat-name` in a post to notify it (its agent gets a nudge). Message one chat directly with "
            + '`loom chats send <id> "…"`. ' + mentions
        )
    return head + (
        "This category's message board is turned off (only the user can turn it back on, from the dashboard). To hand something to "
        'another chat, use `loom chats send <id> "…"`. ' + mentions
    )


def _digest(cat: dict, posts: list[dict], me: str) -> str:
    shown = posts[-MAX_DIGEST_POSTS:]
    lines = [f'Board "{cat["name"]}" — {len(posts)} new post{"s" if len(posts) != 1 else ""} since you last looked:']
    if len(posts) > len(shown):
        lines.append(f"  (… {len(posts) - len(shown)} older unread omitted — `loom board read --all` shows everything)")
    for p in shown:
        who = p.get("from_name") or p.get("from", "?")
        direct = " → you" if board.addressed_to(p, me) else (" → " + ", ".join(t[:8] for t in p["to"]) if p.get("to") else "")
        reply = f" (re #{p['reply_to']})" if p.get("reply_to") else ""
        text = " ".join((p.get("text") or "").split())
        if len(text) > MAX_POST_PREVIEW:
            text = text[: MAX_POST_PREVIEW - 1] + f"… [truncated — `loom board read --seq {p['seq']}`]"
        lines.append(f"  #{p['seq']} {who}{direct}{reply} · {_ago(p['ts'])}: {text}")
    return "\n".join(lines)


def _mentions_block(tokens: list[str], chats: list[dict], me: str, prefer_cat: str | None, cats: dict[str, str], board_on: bool = False) -> str:
    lines = []
    for tok in tokens:
        c = resolve_token(tok, [x for x in chats if x["id"] != me], prefer_category=prefer_cat)
        if not c:
            continue
        cname = cats.get(c.get("category") or "", None)
        where = ", ".join(x for x in (f"category {cname}" if cname else None, f"project {c.get('repo')}" if c.get("repo") else None) if x)
        lines.append(f'  @{tok} = "{title_of(c)}" (chat {c["id"][:8]}{" · " + where if where else ""})')
    if not lines:
        return ""
    return (
        "Mentioned loom chats:\n" + "\n".join(lines) +
        "\n  (reach one with `loom chats send <id> \"…\"`, read it with `loom chats show <id>`"
        + (", or post to the board tagging it with `@name`)" if board_on else ")")
    )


def _state_get(con, key: str) -> str | None:
    r = con.execute("SELECT ws_hash FROM ctx_state WHERE key = ?", (key,)).fetchone()
    return r["ws_hash"] if r else None


def _state_set(con, key: str, val: str) -> None:
    con.execute(
        "INSERT INTO ctx_state (key, ws_hash, updated) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET ws_hash = excluded.ws_hash, updated = excluded.updated",
        (key, val, time.time()),
    )


def _ws_changed(key: str, sig: str, board_on: bool) -> tuple[bool, bool]:
    """(has what we last told this chat changed?, did its board just get switched on?). The board
    flag is tracked on its own so the re-sent block can say "the user just enabled…"."""
    h = hashlib.sha1(sig.encode()).hexdigest()[:16]
    with db.connect() as con:
        prev, prev_flag = _state_get(con, key), _state_get(con, key + ":b")
        _state_set(con, key + ":b", "1" if board_on else "0")
        if prev == h:
            return False, False
        _state_set(con, key, h)
        return True, bool(board_on and prev_flag == "0")


def prompt_context(chat_id: str, prompt: str, *, session_id: str | None = None) -> str:
    """The context to attach to one user message for `chat_id` ("" = attach nothing)."""
    # claude tells us its real session id: if it isn't the one loom launched the chat with (its
    # daemon can hand a chat a pre-warmed session), bind it so the chat follows its conversation.
    if session_id and session_id != chat_id:
        with contextlib.suppress(Exception):
            sessions.bind_session(chat_id, session_id)
    answer = _answer_note(chat_id, prompt)  # for EVERY chat (categorised or not): the user answering a `loom notify`
    prs = prnote.note(chat_id, session_id)  # for EVERY chat: a change in the GitHub status of its own PRs (cache only — never waits on gh; D40)
    setup = setupnote.note(chat_id, session_id)  # for EVERY chat: its worktree's `setup:` is still installing / just finished / failed (D42)
    quoted = _quotes_note(chat_id, prompt, session_id)  # for EVERY chat: text pasted from another loom chat (D44)
    team = teams.note(chat_id, session_id)  # for EVERY chat: it leads a team / reports to a lead (D48)
    kept = _qa_note(chat_id, prompt)  # for EVERY chat: the user marked this message as a question to keep (D52)
    state = categories.get_state()
    cat = categories.category_of(chat_id, state)
    tokens = mention_tokens(prompt)
    if not cat and not tokens:
        solo = [x for x in (answer, setup, prs, quoted, team, kept) if x]
        return "<loom-context>\n" + "\n\n".join(solo) + "\n</loom-context>" if solo else ""  # the common case: free

    chats = loom_chats(state, include_archived=bool(tokens))
    me_row = next((c for c in chats if c["id"] == chat_id), None)
    me_name = title_of(me_row) if me_row else chat_label(chat_id)
    parts: list[str] = [x for x in (answer, setup, prs, quoted, team, kept) if x]

    board_on = bool(cat) and board.is_enabled(cat["id"])
    if cat:
        sibs = siblings_of(chat_id, cat["id"], chats if not tokens else [c for c in chats if not c.get("archived")])
        sig = "|".join([cat["id"], cat["name"], me_name, f"board={int(board_on)}", *sorted(f"{c['id']}:{title_of(c)}" for c in sibs)])
        changed, newly = _ws_changed(f"{chat_id}:{session_id or '-'}", sig, board_on)
        if changed:
            parts.append(_workspace_block(me_name, chat_id, cat, sibs, board_on, newly))
        note = radar.overlap_note(chat_id, cat["id"])  # from the radar's cache — never computed in a hook
        with db.connect() as con:
            rkey = f"{chat_id}:{session_id or '-'}:radar"
            rh = hashlib.sha1(note.encode()).hexdigest()[:16] if note else ""
            if _state_get(con, rkey) != rh:
                _state_set(con, rkey, rh)
                if note:
                    parts.append(note)
        if board_on:  # (a disabled board has no posts to deliver)
            posts = board.unread(cat["id"], chat_id)
            if posts:
                parts.append(_digest(cat, posts, chat_id))
                board.mark_seen(chat_id, cat["id"], posts[-1]["seq"])

    if tokens:
        names = {c["id"]: c["name"] for c in state["categories"]}
        m = _mentions_block(tokens, chats, chat_id, cat["id"] if cat else None, names, board_on)
        if m:
            parts.append(m)

    if not parts:
        return ""
    return "<loom-context>\n" + "\n\n".join(parts) + "\n</loom-context>"


def _quotes_note(chat_id: str, prompt: str, session_id: str | None) -> str:
    try:
        return quotes.note(chat_id, prompt, session_id)
    except Exception:  # noqa: BLE001 — never let the quotes table break a user's message
        return ""


def _qa_note(chat_id: str, prompt: str) -> str:
    try:
        pin = qapins.on_prompt(chat_id, prompt)
        return qapins.note(pin) if pin else ""
    except Exception:  # noqa: BLE001 — never let the Q&A table break a user's message
        return ""


def _answer_note(chat_id: str, prompt: str) -> str:
    """If the chat has unanswered `loom notify` items and the user is now writing in it, say which
    question this message answers (and close the items). A message another agent sent doesn't count."""
    head = (prompt or "")[:400]
    if "[message from another agent in loom" in head or "[message from loom" in head:
        return ""  # a peer's message (or loom's own retry nudge) doesn't answer a question the user was asked
    try:
        items = inbox.resolve_chat(chat_id, "chat")
    except Exception:  # noqa: BLE001 — never let a notification table problem break a user's message
        return ""
    if not items:
        return ""
    now = time.time()
    lines = []
    for it in items:  # (a chat has at most inbox.OPEN_CAP open at once)
        q = " ".join(it["text"].split())
        age = int(max(0, now - it["created"]) // 60)
        lines.append(f'  - "{q[:300]}{"…" if len(q) > 300 else ""}" (asked {age} min ago)')
    return (
        "The user is replying to what you asked them with `loom notify`:\n" + "\n".join(lines) +
        "\nTreat their message as the answer — unless it is clearly about something else."
    )


def mention_slug(name: str) -> str:
    """What the `@@` picker types for a chat (see core/mentions.py)."""
    return slugify(name)
