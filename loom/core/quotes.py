"""Quoting one chat in another (D44): copy a passage in a loom chat, paste it into another chat,
and that chat's agent is told where it came from: which chat, which turn, what was being discussed,
and how to read more.

1. **Copy.** ⌘C with a selection in a chat's terminal (or its copy-text panel) — the dashboard
   (`term/TerminalView.tsx`) POSTs the selected text to `/api/quotes`. `record()` finds the passage
   in that chat's saved transcript (`locate`) and stores the quote together with everything the
   receiving agent will need (source chat, turn, the user message that started it, an excerpt
   around the passage). The slow part — reading a transcript that can be 100+ MB — happens here,
   off the message path, never in the hook.
2. **Paste + send** into another chat. claude's `UserPromptSubmit` hook (`workspace.prompt_context`)
   calls `note()`, which checks the message against the quotes copied in the last day; a match
   attaches a short "this came from chat X" block, once per quote per agent session. A message that
   pastes nothing costs one indexed query and adds nothing. grok/codex have no such hook, so the
   dashboard appends a visible one-line reference to the paste instead (`ref_line`'s wording).
3. **Reading more:** `loom chats show <chat> --around <item>` prints the transcript around it.

Text is compared on its letters and digits only (`alnum` — the rule D39's terminal search uses):
the TUI re-wraps text to the pane width, drops markdown markers and draws bullets/borders with
glyphs, so raw text never matches the transcript, but the letters-and-digits sequence does. The
selection is cut into its rows; the transcript item containing most of them is the anchor. Repeated
text is told apart with a hint from the terminal: how many of the user's own `❯` messages come after
the selection (counted from the newest, because the terminal may have dropped its oldest scrollback).
"""

from __future__ import annotations

import bisect
import contextlib
import json
import re
import secrets
import time
from datetime import datetime

from loom.core import categories, db, manager, sessions

QUOTE_TTL_S = 24 * 3600  # a copied quote is recognised in messages sent within this long
KEEP_S = 7 * 86400  # rows older than this are pruned
MIN_ALNUM = 12  # shorter selections (a word, an id) aren't recorded — too likely to be typed anyway
MAX_TEXT = 20_000  # we store at most this much of a selection
MAX_CHUNKS = 32  # rows of a selection used to find it (sampled evenly from a long one)
MAX_PER_MESSAGE = 3
CTX_CHARS = 320  # excerpt: this much text on each side of the quoted part
MARK_HEAD = 90  # the quoted part itself is in the user's message already — the excerpt shows its ends only
PROMPT_MAX = 300
_WS_RE = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[\W_]+")
_LEAD_GLYPHS = re.compile(r"^[^\w\"'`(\[<]+")


def alnum(s: str) -> str:
    """Letters and digits only, lowercased (any script) — what "the same text" means across the
    terminal and the transcript."""
    return _NON_ALNUM.sub("", (s or "").lower())


def _alnum_map(s: str) -> tuple[str, list[int]]:
    """`alnum(s)` plus, for each of its characters, the index in `s` it came from."""
    out: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(s):
        for c in ch.lower():
            if c.isalnum():
                out.append(c)
                idx.append(i)
    return "".join(out), idx


def _one_line(s: str) -> str:
    return _WS_RE.sub(" ", s or "").strip()


def _clip(s: str, n: int) -> str:
    s = _one_line(s)
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def is_prompt(it: dict) -> bool:
    """A message the user typed — not a slash-command wrapper, an interrupt marker or the compaction
    summary (mirrors `isPrompt` in dashboard/src/term/searchModel.ts)."""
    if it.get("kind") != "user":
        return False
    t = (it.get("text") or "").strip()
    if not t:
        return bool(it.get("images"))
    return not t.startswith(("<", "[Request interrupted", "This session is being continued from a previous conversation"))


def _tool_arg(t: dict) -> str:
    inp = t.get("input")
    if isinstance(inp, dict):
        for k in ("command", "file_path", "pattern", "path", "url", "query", "description", "prompt"):
            if inp.get(k):
                return str(inp[k])
        return json.dumps(inp)[:2000]
    return "" if inp is None else str(inp)


def _fields(it: dict, *, deep: bool) -> list[tuple[str, str]]:
    """(what it is, raw text) for the parts of a transcript item. `deep` adds what the TUI collapses
    or hides — tool output and thinking — which is where most of a transcript's bytes are."""
    if it.get("kind") == "user":
        return [("the user's own message", it.get("text") or "")]
    if it.get("kind") == "error":
        return [("an API error notice", it.get("text") or "")]
    out = [("the agent's reply", it.get("text") or "")] if it.get("text") else []
    for t in it.get("tools") or []:
        name, arg = t.get("name") or "tool", _tool_arg(t)
        out.append((f"a {name} call", arg))
        if deep and t.get("result"):
            out.append((f"the output of {name}({_clip(arg, 60)})", str(t["result"])))
    if deep and it.get("thinking"):
        out.append(("the agent's thinking", it["thinking"]))
    return out


def _chunks(text: str) -> list[str]:
    """The selection's rows as letters and digits — each is a substring of the transcript even though
    the terminal wrapped the text at other points. Rows too short to tell apart are dropped."""
    out: list[str] = []
    for line in (text or "").splitlines():
        a = alnum(line)
        if len(a) >= 6 and a not in out:
            out.append(a)
    if not out:
        a = alnum(text)
        if len(a) >= 4:
            out = [a]
    if len(out) > MAX_CHUNKS:  # a huge selection: rows sampled evenly, first and last kept
        step = (len(out) - 1) / (MAX_CHUNKS - 1)
        out = [out[round(i * step)] for i in range(MAX_CHUNKS)]
    return out


def _scores(items: list[dict], chunks: list[str], *, deep: bool) -> list[int]:
    """Per item: how many characters of the selection's rows occur in it."""
    parts: list[str] = []
    starts: list[int] = []
    pos = 0
    for it in items:
        a = alnum("\n".join(t for _, t in _fields(it, deep=deep)))
        starts.append(pos)
        parts.append(a)
        pos += len(a)
    hay = "".join(parts)
    score = [0] * len(items)
    for c in chunks:
        hit: set[int] = set()
        p = hay.find(c)
        while p != -1 and len(hit) < 400:
            i = bisect.bisect_right(starts, p) - 1
            # a chunk straddling two items' boundary isn't really "in" either; skip it
            if p + len(c) <= starts[i] + len(parts[i]):
                hit.add(i)
            p = hay.find(c, p + 1)
        for i in hit:
            score[i] += len(c)
    return score


def _turn_window(items: list[dict], prompts_after: int | None) -> list[tuple[int, int]]:
    """Item ranges to look in, nearest first: the turn the terminal says the selection is in, then
    a turn either side (a slash command shows a `❯` row but isn't a prompt in the transcript), then
    two either side, then everything."""
    every = [(0, len(items))]
    if prompts_after is None or prompts_after < 0:
        return every
    ps = [i for i, it in enumerate(items) if is_prompt(it)]
    t = len(ps) - 1 - prompts_after  # index (in ps) of the prompt that opened the selection's turn; -1 = before the first

    def rng(a: int, b: int) -> tuple[int, int]:
        lo = ps[a] if 0 <= a < len(ps) else 0
        hi = ps[b + 1] if 0 <= b + 1 < len(ps) else len(items)
        return (lo, hi)

    if t < -1:  # the terminal has more `❯` rows than the transcript has prompts
        return every
    return [rng(t, t), rng(max(t - 1, -1), t + 1), rng(max(t - 2, -1), t + 2), *every]


def locate(items: list[dict], text: str, *, prompts_after: int | None = None, item: int | None = None) -> dict | None:
    """Where a selection sits in a transcript: {item, lo, hi, coverage, deep} or None. `item` is an
    exact position from a view that knows it (the copy-text panel), checked against the text."""
    chunks = _chunks(text)
    if not chunks or not items:
        return None
    total = sum(len(c) for c in chunks)
    for deep in (False, True):
        score = _scores(items, chunks, deep=deep)
        best_all = max(score)
        if not best_all:
            continue
        if item is not None and 0 <= item < len(items) and score[item]:
            best = item
        else:
            best = -1
            for lo, hi in _turn_window(items, prompts_after):
                cands = [i for i in range(lo, hi) if score[i]]
                if not cands:
                    continue
                b = max(cands, key=lambda i: (score[i], i))  # ties → the newest
                if score[b] >= 0.6 * best_all:
                    best = b
                    break
        lo = hi = best
        for step in (-1, 1):  # the selection can run across neighbouring items (a prompt and its reply)
            j, gap = best + step, 0
            while 0 <= j < len(items) and abs(j - best) <= 40 and gap <= 2:
                if score[j]:
                    lo, hi, gap = min(lo, j), max(hi, j), 0
                else:
                    gap += 1
                j += step
        found = set()
        for c in chunks:
            if any(c in alnum("\n".join(t for _, t in _fields(items[i], deep=deep))) for i in range(lo, hi + 1)):
                found.add(c)
        coverage = sum(len(c) for c in found) / total
        if coverage < 0.5 and not deep:
            continue  # mostly not in what the TUI shows: try tool output and thinking too
        return {"item": best, "lo": lo, "hi": hi, "coverage": round(coverage, 2), "deep": deep, "chunks": chunks}
    return None


def _excerpt(it: dict, chunks: list[str], deep: bool) -> tuple[str, str]:
    """(what part of the item the quote is in, its text around the quote with the quoted part between
    »«). Only the ends of the quoted part are shown — the receiving agent has it in full."""
    for label, raw in _fields(it, deep=deep):
        a, idx = _alnum_map(raw)
        first = next((c for c in chunks if c in a), None)
        if first is None:
            continue
        s = a.find(first)
        e = s + len(first)
        for c in chunks:
            p = a.find(c, s)
            if p != -1:
                e = max(e, p + len(c))
        rs, re_ = idx[s], idx[e - 1] + 1
        marked = _one_line(raw[rs:re_])
        if len(marked) > 2 * MARK_HEAD + 5:
            marked = marked[:MARK_HEAD].rstrip() + " … " + marked[-MARK_HEAD:].lstrip()
        before = _one_line(raw[max(0, rs - CTX_CHARS) : rs])
        after = _one_line(raw[re_ : re_ + CTX_CHARS])
        lead = "… " if rs > CTX_CHARS else ""
        tail = " …" if re_ + CTX_CHARS < len(raw) else ""
        gap = "" if after[:1] in ".,;:!?)]}'\"" else " "
        return label, f"{lead}{before} »{marked}«{gap}{after}{tail}".strip()
    return "", ""


def _chat_meta(chat_id: str) -> dict:
    ov = sessions.get_overlay(chat_id)
    row = task = None
    with contextlib.suppress(Exception):  # a name is nice to have, never worth failing the copy
        row = sessions.get_chat(chat_id)
    with contextlib.suppress(Exception):
        task = manager.task_for_chat(chat_id)
    cat = categories.category_of(chat_id)
    return {
        "title": ov.get("name") or (row or {}).get("title") or (task.branch if task else None) or chat_id[:8],
        "repo": (task.repo if task else None) or (row or {}).get("repo"),
        "branch": (task.branch if task else None) or (row or {}).get("branch"),
        "category": cat["name"] if cat else None,
        "agent": ov.get("agent") or (row or {}).get("agent") or "claude",
    }


def context_for(chat_id: str, text: str, *, prompts_after: int | None = None, item: int | None = None) -> dict:
    """Everything the receiving agent will be told about a quote from `chat_id` (computed now, at copy time)."""
    items = sessions.get_transcript(chat_id)
    ctx: dict = {"chat": _chat_meta(chat_id), "items": len(items), "found": False}
    loc = locate(items, text, prompts_after=prompts_after, item=item)
    if not loc:
        return ctx
    best = loc["item"]
    ps = [i for i, it in enumerate(items) if is_prompt(it)]
    turn = bisect.bisect_right(ps, best)  # prompts at or before the anchor = the turn number (1-based; 0 = before any)
    where, excerpt = _excerpt(items[best], loc["chunks"], loc["deep"])
    ctx.update(
        found=True, item=best, lo=loc["lo"], hi=loc["hi"], coverage=loc["coverage"], where=where, excerpt=excerpt,
        ts=items[best].get("ts"), turn=turn, turns=len(ps),
    )
    if turn and ps[turn - 1] != best:
        ctx["prompt"] = _clip(items[ps[turn - 1]].get("text") or "[image]", PROMPT_MAX)
    if turn < len(ps):  # the conversation went on after it: what the user said next
        ctx["next_prompt"] = _clip(items[ps[turn]].get("text") or "[image]", 200)
        ctx["turns_after"] = len(ps) - turn
    return ctx


def record(chat_id: str, text: str, *, prompts_after: int | None = None, item: int | None = None) -> dict:
    """Store a quote copied from `chat_id`. Copying the same text again within a minute updates the
    existing quote (⌘C pressed twice) instead of adding another."""
    text = (text or "")[:MAX_TEXT]
    a = alnum(text)
    if len(a) < MIN_ALNUM:
        return {"recorded": False, "reason": f"too short to recognise (needs {MIN_ALNUM}+ letters/digits)"}
    chat_id = sessions.canonical_id(chat_id)
    ctx = context_for(chat_id, text, prompts_after=prompts_after, item=item)
    now = time.time()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        prev = con.execute(
            "SELECT id FROM quotes WHERE chat_id = ? AND alnum = ? AND created > ? ORDER BY created DESC LIMIT 1",
            (chat_id, a, now - 60),
        ).fetchone()
        qid = prev["id"] if prev else secrets.token_hex(4)
        con.execute(
            "INSERT INTO quotes (id, chat_id, created, text, alnum, ctx) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET created = excluded.created, text = excluded.text, ctx = excluded.ctx",
            (qid, chat_id, now, text, a, json.dumps(ctx)),
        )
        con.execute("DELETE FROM quotes WHERE created < ?", (now - KEEP_S,))
        con.execute("COMMIT")
    return {
        "recorded": True, "id": qid, "chat_id": chat_id, "title": ctx["chat"]["title"], "agent": ctx["chat"]["agent"],
        "found": ctx["found"], "item": ctx.get("item"), "where": ctx.get("where"), "turn": ctx.get("turn"),
        "ref": ref_line(chat_id, ctx),
    }


def ref_line(chat_id: str, ctx: dict) -> str:
    """The one-line reference appended to a paste into an agent that has no prompt hook (grok, codex)."""
    title = ctx["chat"]["title"].replace('"', "'")
    where = f" --around {ctx['item']}" if ctx.get("found") else ""
    return f'[quoted from loom chat "{title}" ({chat_id[:8]}) — `loom chats show {chat_id[:8]}{where}` for the context]'


def _when(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        d = datetime.fromisoformat(ts).astimezone()
    except ValueError:
        return ""
    ago = max(0.0, time.time() - d.timestamp())
    rel = next((f"{int(ago // s)}{u} ago" for u, s in (("d", 86400), ("h", 3600), ("m", 60)) if ago >= s), "just now")
    return f"{d:%b} {d.day} {d:%H:%M}, {rel}"


def _block(q: dict) -> str:
    ctx = json.loads(q["ctx"] or "{}")
    c = ctx.get("chat") or {}
    sid = q["chat_id"][:8]
    about = " · ".join(
        x for x in (f"chat {sid}", c.get("repo") and f"project {c['repo']}", c.get("branch") and f"branch {c['branch']}",
                    c.get("category") and f"category {c['category']}", c.get("agent")) if x
    )
    shown = _LEAD_GLYPHS.sub("", _one_line(q["text"]))  # drop the TUI's bullets / `⏺` / `❯` the selection started with
    head = f'  ❝{_clip(shown, 70)}❞ — copied from "{c.get("title") or sid}" ({about})'
    if not ctx.get("found"):
        return head + (
            ".\n    loom couldn't place it in that chat's saved conversation (it may be from its input box, or output the "
            f"transcript doesn't keep). `loom chats show {sid}` shows that chat's latest messages."
        )
    lines = [head + ":"]
    turn = f"turn {ctx['turn']} of {ctx['turns']}" if ctx.get("turn") else "before the user's first message"
    when = _when(ctx.get("ts"))
    lines.append(f"    where: {ctx.get('where') or 'the conversation'}, {turn}" + (f" ({when})" if when else ""))
    if ctx.get("prompt"):
        lines.append(f'    that turn began with the user asking: "{ctx["prompt"]}"')
    if ctx.get("excerpt"):
        lines.append(f'    around it (quoted part »…«): "{ctx["excerpt"]}"')
    if ctx.get("next_prompt"):
        n = ctx.get("turns_after") or 1
        lines.append(f'    the chat went on for {n} more turn{"s" if n != 1 else ""} — next the user said: "{ctx["next_prompt"]}"')
    lines.append(f"    read more around it: `loom chats show {sid} --around {ctx['item']}` · ask that chat's agent: `loom chats ask {sid} \"…\"`")
    return "\n".join(lines)


def note(chat_id: str, prompt: str, session_id: str | None = None) -> str:
    """For the prompt hook: the quotes (copied from OTHER chats in the last day) that this message
    contains, each told once per agent session. "" when there are none — the common case."""
    pa = alnum(prompt)
    if len(pa) < MIN_ALNUM:
        return ""
    now = time.time()
    with db.connect() as con:
        rows = con.execute(
            "SELECT * FROM quotes WHERE created > ? AND chat_id != ? ORDER BY created DESC LIMIT 60",
            (now - QUOTE_TTL_S, chat_id),
        ).fetchall()
        hits: list[dict] = []
        for r in rows:
            if r["alnum"] not in pa:
                continue
            if any(r["alnum"] in h["alnum"] for h in hits):
                continue  # the same text (or part of a longer quote already matched) copied earlier: the newest copy wins
            hits.append(dict(r))
        if not hits:
            return ""
        hits = [h for h in hits if not any(h is not o and h["alnum"] in o["alnum"] for o in hits)]
        out = []
        for h in hits[:MAX_PER_MESSAGE]:
            key = f"quote:{chat_id}:{session_id or '-'}:{h['id']}"
            if con.execute("SELECT 1 FROM ctx_state WHERE key = ?", (key,)).fetchone():
                continue  # already told this agent session about this quote
            con.execute(
                "INSERT INTO ctx_state (key, ws_hash, updated) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET updated = excluded.updated",
                (key, "1", now),
            )
            out.append(_block(h))
    if not out:
        return ""
    return "The user's message quotes text they copied from another loom chat — where it came from:\n" + "\n".join(out)
