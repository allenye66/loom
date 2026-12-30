"""Q&A (D43, ported for agents in D50): your messages, each with the agent's answer — built read-only from the saved transcript.

The dashboard builds this in the browser (dashboard/src/term/qaModel.ts); this is the same algorithm in Python so an agent can read ITS OWN Q&A — what the user asked it and what
it answered, after its context was compacted or it was restarted — with `loom chats qa`. Keep the two in step.

A TURN is one message the user sent, up to the next one. Who the agent is talking to decides where its lines go: a message another agent typed into an idle chat starts a turn of
its own (everything the agent says until the next message is a reply TO THAT PEER); one that arrives while the agent is busy (`queued`) folds into the running turn — the agent's first
line after it is its reply to the peer; everything else is the agent talking about the user's message, and the answer is picked from that alone.
"""

from __future__ import annotations

import re

from loom.core import sessions

PEER_PREFIX = sessions.PEER_PREFIX
LOOM_PREFIX = "[message from loom"
MIN_ANSWER = 60  # a closing line shorter than this ("Replied to the planner.") isn't the answer if a real one came before it
REAL_ANSWER = 200


def is_prompt(it: dict) -> bool:
    """A message typed to the agent — not a slash-command wrapper, an interrupt marker, or the compaction summary the harness injects."""
    if it.get("kind") != "user":
        return False
    t = str(it.get("text") or "").strip()
    if not t:
        return bool(it.get("images"))
    return not (t.startswith("<") or t.startswith("[Request interrupted") or t.startswith("This session is being continued from a previous conversation"))


def is_peer(it: dict) -> bool:
    if it.get("kind") != "user":
        return False
    t = str(it.get("text") or "").lstrip()
    return bool(it.get("peer")) or t.startswith(PEER_PREFIX) or t.startswith(LOOM_PREFIX)


def is_mine(it: dict) -> bool:
    return is_prompt(it) and not is_peer(it)


def parse_peer(text: str) -> tuple[str, str]:
    """`[message from another agent in loom — chat "x" (ab12cd34), not the user]` + the message → (who, what they said)."""
    t = text.lstrip()
    m = re.match(r"\[message from another agent in loom\s*[—-]\s*([^\]]*?),\s*not the user\]\s*", t)
    if m:
        return m.group(1), t[m.end():]
    nl = t.find("\n")
    if t.startswith(LOOM_PREFIX):
        return "loom", t[len(LOOM_PREFIX):] if nl == -1 else t[nl + 1:]
    return "another agent", t[len(PEER_PREFIX):] if nl == -1 else t[nl + 1:]


def pick_answer(replies: list[dict]) -> dict | None:
    """Normally the LAST thing the agent said (the conclusion after its tool calls); but a turn ending on a throwaway line ("Sent the reply.") after answering properly → the longest earlier reply."""
    if not replies:
        return None
    last = replies[-1]
    if len(last["text"]) >= MIN_ANSWER:
        return last
    best = None
    for r in replies:
        if len(r["text"]) >= REAL_ANSWER and (best is None or len(r["text"]) >= len(best["text"])):
            best = r
    return best or last


def build_qa(items: list[dict]) -> list[dict]:
    turns: list[dict] = []
    cur: dict | None = None
    seg: dict | None = None  # a typed peer message whose turn we're in (None = the agent is on the user's message)
    pending: list[dict] = []  # queued peers still waiting for the agent's first line after them
    moved: list[tuple[dict, dict]] = []  # replies taken out of the agent's lines for the user's message

    def settle(t: dict) -> None:
        # the one ambiguity: a queued peer arrived right at the end, and the agent's first line after it is long — that is the answer, not a reply to the peer
        last_mine = t["replies"][-1]["idx"] if t["replies"] else -1
        tail = moved[-1] if moved else None
        if tail and tail[1]["idx"] > last_mine and len(tail[1]["text"]) >= REAL_ANSWER:
            t["replies"].append(tail[1])
        t["answer"] = pick_answer(t["replies"])

    n = 0
    for idx, it in enumerate(items):
        if is_mine(it):
            if cur:
                settle(cur)
            n += 1
            cur = {"n": n, "q_idx": idx, "q": str(it.get("text") or ""), "ts": it.get("ts"), "answer": None, "replies": [], "peers": [], "tools": 0, "live": False}
            turns.append(cur)
            seg, pending, moved = None, [], []
            continue
        if cur is None:
            continue
        if is_peer(it):
            label, body = parse_peer(str(it.get("text") or ""))
            p = {"idx": idx, "label": label, "text": body, "queued": bool(it.get("queued")), "reply": None}
            cur["peers"].append(p)
            if p["queued"]:
                pending.append(p)
            else:
                seg, pending = p, []
            continue
        if it.get("kind") != "assistant":
            continue
        cur["tools"] += len(it.get("tools") or [])
        text = str(it.get("text") or "").strip()
        if not text:
            continue
        reply = {"idx": idx, "text": text}
        if seg is not None:
            seg["reply"] = reply
        elif pending:
            pending[0]["reply"] = reply
            moved.append((pending[0], reply))
            pending = []
        else:
            cur["replies"].append(reply)
    if cur:
        settle(cur)
    if turns:
        turns[-1]["live"] = True
    return turns
