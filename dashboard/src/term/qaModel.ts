import { isMine, isPeer, LOOM_PREFIX, PEER_PREFIX, type Result } from './searchModel';

// Q&A (D43): your messages, each with the agent's answer — built read-only from the saved transcript.
//
// When agents collaborate, a chat's terminal fills with everything that isn't your conversation: dozens of narration lines per turn, the tool calls, and
// messages other agents sent in. Coming back to a question you asked, the answer is somewhere in that. This groups the transcript into TURNS — one per
// message you sent, running up to the next one — and pulls out of each the answer (what the agent finally said), the rest of what it said, the peer
// messages that arrived meanwhile, and how many tool calls it made, so you can read the answer without scrolling the terminal to find it.

export interface QaReply {
  idx: number; // position in the transcript (for jumping to it)
  text: string;
}
export interface QaPeer {
  idx: number;
  label: string; // "chat "planner" (ab12cd34)"
  text: string; // what they said, without the provenance line
  queued: boolean; // arrived while the agent was busy
  reply: QaReply | null; // what the agent said back (its last line in the turn the message started, or its first line after a queued one)
}
export interface QaTurn {
  n: number; // 1 = the first message you sent
  qIdx: number;
  q: any; // the transcript item
  ts: string | null;
  answer: QaReply | null;
  replies: QaReply[]; // the agent's lines for YOUR message, oldest first (the answer is one of them) — not its replies to peers
  peers: QaPeer[];
  tools: number; // every tool call in the span, including those made for peers
  live: boolean; // the newest turn: the agent may still be working on it
}

const MIN_ANSWER = 60; // a closing line shorter than this ("Replied to the planner.") isn't the answer if a real one came before it
const REAL_ANSWER = 200;

/** `[message from another agent in loom — chat "x" (ab12cd34), not the user]` + the message → who, and what they said. */
export function parsePeer(text: string): { label: string; body: string } {
  const t = text.trimStart();
  const m = /^\[message from another agent in loom\s*[—-]\s*([^\]]*?),\s*not the user\]\s*/.exec(t);
  if (m) return { label: m[1], body: t.slice(m[0].length) };
  const nl = t.indexOf('\n');
  if (t.startsWith(LOOM_PREFIX)) return { label: 'loom', body: nl === -1 ? t.slice(LOOM_PREFIX.length) : t.slice(nl + 1) }; // loom's own retry nudge
  return { label: 'another agent', body: nl === -1 ? t.slice(PEER_PREFIX.length) : t.slice(nl + 1) };
}

/** The answer among a turn's replies: normally the LAST thing the agent said (the conclusion after its tool calls). The exception is a turn that ends on a
 *  throwaway line — "Sent the reply." after answering the question properly — where the longest earlier reply wins. */
export function pickAnswer(replies: QaReply[]): QaReply | null {
  if (!replies.length) return null;
  const last = replies[replies.length - 1];
  if (last.text.length >= MIN_ANSWER) return last;
  let best: QaReply | null = null;
  for (const r of replies) if (r.text.length >= REAL_ANSWER && (!best || r.text.length >= best.text.length)) best = r;
  return best ?? last;
}

/** Group the transcript into turns, one per message you sent. WHO the agent is talking to decides where its lines go:
 *  - a message from another agent typed into an idle chat starts a turn of its own, so everything the agent says until the next message is a reply TO THAT PEER;
 *  - one that arrives while the agent is busy (queued) is folded into the running turn — the agent's first line after it is its reply to the peer;
 *  - everything else is the agent talking about your message, and the answer is picked from that alone.
 *  (Without this, "the last thing the agent said" is "Noted: pipeline 105 is green" — a reply to a peer, sitting after the real answer.) */
export function buildQa(items: any[] | undefined): QaTurn[] {
  const turns: QaTurn[] = [];
  if (!items) return turns;
  let cur: QaTurn | null = null;
  let n = 0;
  let seg: QaPeer | null = null; // a typed peer message whose turn we're in (null = the agent is on your message)
  let pending: QaPeer[] = []; // queued peers still waiting for the agent's first line after them
  let moved: { peer: QaPeer; reply: QaReply }[] = []; // replies we took out of the agent's lines for your message
  const settle = (t: QaTurn) => {
    // The one ambiguity: a queued peer arrived right at the end, and the agent's first line after it is long — that is the answer, not a reply to the peer.
    const lastMine = t.replies[t.replies.length - 1]?.idx ?? -1;
    const tail = moved.length ? moved[moved.length - 1] : null;
    if (tail && tail.reply.idx > lastMine && tail.reply.text.length >= REAL_ANSWER) t.replies.push(tail.reply);
    t.answer = pickAnswer(t.replies);
  };
  items.forEach((it, idx) => {
    if (isMine(it)) {
      if (cur) settle(cur);
      cur = { n: ++n, qIdx: idx, q: it, ts: it.ts ?? null, answer: null, replies: [], peers: [], tools: 0, live: false };
      turns.push(cur);
      seg = null;
      pending = [];
      moved = [];
      return;
    }
    if (!cur) return;
    if (isPeer(it)) {
      const { label, body } = parsePeer(String(it.text ?? ''));
      const p: QaPeer = { idx, label, text: body, queued: !!it.queued, reply: null };
      cur.peers.push(p);
      if (p.queued) pending.push(p);
      else {
        seg = p;
        pending = [];
      }
      return;
    }
    if (it.kind !== 'assistant') return;
    cur.tools += (it.tools ?? []).length;
    const text = String(it.text ?? '').trim();
    if (!text) return;
    const reply = { idx, text };
    if (seg) seg.reply = reply; // the last line of a peer's turn is the reply to it
    else if (pending.length) {
      pending[0].reply = reply;
      moved.push({ peer: pending[0], reply });
      pending = [];
    } else cur.replies.push(reply);
  });
  if (cur) settle(cur);
  if (turns.length) turns[turns.length - 1].live = true;
  return turns;
}

/** The turns matching `query` (in the question, any reply, or a peer message); all of them when it's empty. Oldest first, like the transcript. */
export function filterQa(turns: QaTurn[], query: string): QaTurn[] {
  const q = query.trim().toLowerCase();
  if (!q) return turns;
  const has = (s: string) => s.toLowerCase().includes(q);
  return turns.filter((t) => has(String(t.q.text ?? '')) || t.replies.some((r) => has(r.text)) || t.peers.some((p) => has(p.text)));
}

const oneLine = (s: string, n: number) => {
  const t = s.replace(/\s+/g, ' ').trim();
  return t.length > n ? t.slice(0, n) + ' …' : t;
};

/** A turn as a search Result — pointing at the answer (what you came for), or at your question if the agent hasn't said anything yet — so the
 *  panel's jump machinery and the floating ‹ older / newer › bar work on turns. */
export function turnResult(items: any[], t: QaTurn): Result {
  const idx = t.answer?.idx ?? t.qIdx;
  return { idx, it: items[idx], snip: { text: oneLine(t.answer?.text ?? String(t.q.text ?? ''), 240), count: 0 }, n: t.n };
}

/** The same turn, pointing at your question. */
export function questionResult(t: QaTurn): Result {
  return { idx: t.qIdx, it: t.q, snip: { text: oneLine(String(t.q.text ?? ''), 240), count: 0 }, n: t.n };
}
