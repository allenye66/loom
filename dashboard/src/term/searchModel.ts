import type { IBuffer, Terminal } from '@xterm/xterm';
import { findSentMessages } from './messageNav';

// In-chat search, the model half (D39). The panel searches the saved TRANSCRIPT; "jump to" then has to find that same message in xterm's SCROLLBACK, where
// claude has re-wrapped it to the pane width, dropped markdown markers, collapsed tool output and shown pasted blocks as placeholders. So nothing here compares
// raw text: both sides are reduced to their letters and digits (`alnum`), which is immune to wrapping, bullets, `**bold**`, backticks and spacing.
// Your own prompts are matched positionally too (they're drawn as shaded `❯` rows — messageNav.findSentMessages), which survives the placeholder cases.

export type SearchMode = 'all' | 'mine' | 'qa';

/** One-line description of a tool call (shared with the copy panel). */
export function toolLine(t: any): string {
  const i = t?.input || {};
  const arg = i.command ?? i.file_path ?? i.pattern ?? i.path ?? '';
  return `→ ${t?.name ?? 'tool'}${arg ? ` ${typeof arg === 'string' ? arg : JSON.stringify(arg)}` : ''}`;
}

/** The argument a tool call is shown with (the command, path or pattern) — the TUI draws it as `Bash(<command>)` / `Update(<path>)`, so unlike the tool's
 *  name (`Edit` in the transcript vs `Update` on screen) it matches. */
export function toolArg(t: any): string {
  const i = t?.input || {};
  const arg = i.command ?? i.file_path ?? i.pattern ?? i.path ?? '';
  return typeof arg === 'string' ? arg : JSON.stringify(arg);
}

/** Everything searchable in a transcript item: its text, thinking, and tool calls/results. */
export function itemContent(it: any): string {
  const parts: string[] = [];
  if (it.text) parts.push(it.text);
  if (it.thinking) parts.push(it.thinking);
  for (const t of it.tools ?? []) {
    parts.push(toolLine(t));
    if (t.result) parts.push(String(t.result));
  }
  return parts.join('\n');
}

/** A ±ctx-char window around the FIRST match of `q` in `content` (whitespace-collapsed, with ellipses), plus how many times `q` occurs in all of it. */
export function makeSnippet(content: string, q: string, ctx = 100): { text: string; count: number } | null {
  const lower = content.toLowerCase();
  const ql = q.toLowerCase();
  const first = lower.indexOf(ql);
  if (first === -1) return null;
  let count = 0;
  for (let p = first; p !== -1; p = lower.indexOf(ql, p + ql.length)) count++;
  const start = Math.max(0, first - ctx);
  const end = Math.min(content.length, first + q.length + ctx);
  let text = content.slice(start, end).replace(/\s+/g, ' ').trim();
  if (start > 0) text = '… ' + text;
  if (end < content.length) text += ' …';
  return { text, count };
}

/** A message you actually typed — not a slash-command wrapper (`<command-name>…`), an interrupt marker, or the compaction summary the harness injects. */
export function isPrompt(it: any): boolean {
  if (it?.kind !== 'user') return false;
  const t = String(it.text ?? '').trim();
  if (!t) return !!it.images?.length; // an image sent on its own
  if (t.startsWith('<')) return false;
  if (/^\[Request interrupted/.test(t)) return false;
  if (/^This session is being continued from a previous conversation/.test(t)) return false;
  return true;
}

/** What loom's `chats send` puts on the first line of a message one AGENT types into another's chat (core/sessions.PEER_PREFIX). */
export const PEER_PREFIX = '[message from another agent in loom';
/** …and what loom itself types in to get a chat going after an API error (core/recovery.py): not you either. */
export const LOOM_PREFIX = '[message from loom';

/** A message another loom agent sent into this chat — drawn as a `❯` row in the terminal like yours (so `isPrompt` is true for it), but not yours. */
export function isPeer(it: any): boolean {
  if (it?.kind !== 'user') return false;
  const t = String(it.text ?? '').trimStart();
  return it.peer === true || t.startsWith(PEER_PREFIX) || t.startsWith(LOOM_PREFIX);
}

/** A message YOU sent: a prompt that no other agent wrote. This — not `isPrompt`, which mirrors what the terminal draws — is what "my messages" and Q&A are about. */
export const isMine = (it: any): boolean => isPrompt(it) && !isPeer(it);

export interface Result {
  idx: number; // position in the transcript (chronological)
  it: any;
  snip: { text: string; count: number };
  n: number | null; // for your own messages: which of them this is (1 = the first you sent)
}

/** Matching messages, oldest first. `mine` = only the messages you sent (all of them when there's no query). `all` needs a query. */
export function computeResults(items: any[] | undefined, query: string, mode: SearchMode): Result[] {
  const out: Result[] = [];
  if (!items) return out;
  const q = query.trim();
  if (mode === 'mine') {
    let n = 0;
    items.forEach((it, idx) => {
      if (!isMine(it)) return;
      n++;
      const text = String(it.text ?? '') || '[image]';
      const snip = q ? makeSnippet(text, q) : { text: text.replace(/\s+/g, ' ').trim().slice(0, 240) + (text.length > 240 ? ' …' : ''), count: 0 };
      if (snip) out.push({ idx, it, snip, n });
    });
    return out;
  }
  if (!q) return out;
  const ql = q.toLowerCase();
  let n = 0;
  items.forEach((it, idx) => {
    if (isMine(it)) n++;
    const content = itemContent(it);
    if (!content.toLowerCase().includes(ql)) return;
    const snip = makeSnippet(content, q);
    if (snip) out.push({ idx, it, snip, n: isMine(it) ? n : null });
  });
  return out;
}

/** Letters and digits only, lowercased (any script) — what "the same text" means across the transcript and the terminal. */
export const alnum = (s: string): string => s.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');

export type JumpTarget =
  | { kind: 'prompt'; a: string; sameAfter: number; after: number }
  | { kind: 'text'; chunks: string[]; afters: number[]; exacts: boolean[] } // `exacts[i]`: chunk i is the matched text itself (else the nearest visible thing)
  | { kind: 'none'; why: string };

/** What to look for in the terminal for a result. `after*` count the LATER transcript items like this one: the terminal may have dropped the oldest
 *  scrollback, so a repeated message is matched counting back from the end, not forward from the start. */
export function targetFor(items: any[], r: Result, query: string): JumpTarget {
  const it = r.it;
  if (isPrompt(it)) {
    const a = alnum(String(it.text ?? '')).slice(0, 48);
    let sameAfter = 0;
    let after = 0;
    for (let i = r.idx + 1; i < items.length; i++) {
      if (!isPrompt(items[i])) continue;
      after++;
      if (a && alnum(String(items[i].text ?? '')).startsWith(a)) sameAfter++;
    }
    return { kind: 'prompt', a, sameAfter, after };
  }
  const text = String(it.text ?? '');
  const q = query.trim().toLowerCase();
  const chunks: { c: string; exact: boolean }[] = [];
  const push = (c: string, exact: boolean, min = 10) => {
    if (c.length >= min && !chunks.some((x) => x.c === c)) chunks.push({ c, exact });
  };
  const at = q ? text.toLowerCase().indexOf(q) : -1;
  if (at >= 0) for (const w of [70, 30]) push(alnum(text.slice(Math.max(0, at - w), at + q.length + w)), true);
  // A match in tool output or thinking is collapsed in the TUI. The closest visible things are the tool call it belongs to, then the message's own text.
  const tools: any[] = it.tools ?? [];
  for (const t of tools) if (q && `${toolLine(t)} ${String(t.result ?? '')}`.toLowerCase().includes(q)) push(alnum(toolArg(t)), false);
  push(alnum(text.slice(0, 80)), false, 4); // a short reply ("Noted.") is still worth a try: matched counting back from the newest, like everything else
  for (const t of tools.slice(0, 3)) push(alnum(toolArg(t)), false);
  if (!chunks.length) return { kind: 'none', why: 'that message has nothing visible in the terminal (only thinking, or a tool call too short to find)' };
  // How many times does each chunk appear in what comes AFTER this message? (your prompts are on screen too, so they count)
  const afters = chunks.map(({ c }) => {
    let k = 0;
    for (let i = r.idx + 1; i < items.length; i++) k += countOcc(visibleA(items[i]), c);
    return k;
  });
  return { kind: 'text', chunks: chunks.map((x) => x.c), afters, exacts: chunks.map((x) => x.exact) };
}

const countOcc = (hay: string, needle: string): number => {
  let k = 0;
  for (let p = hay.indexOf(needle); p !== -1; p = hay.indexOf(needle, p + needle.length)) k++;
  return k;
};

/** What a later message would show in the terminal, as letters and digits: its text and its tool calls' arguments. */
const visibleA = (it: any): string => alnum(`${it.text ?? ''} ${(it.tools ?? []).map(toolArg).join(' ')}`);

export type LocateResult =
  | { ok: true; row: number; rows: number; context: number; approx: boolean }
  | { ok: false; reason: string };

const OLDER = 'it’s older than the scrollback the terminal still holds — restart the agent (↻) to bring the whole conversation back';
const NOT_SHOWN = 'that text isn’t in the terminal — tool output and thinking are collapsed there; the transcript above has it';

function rowsText(buf: IBuffer, row: number, rows: number): string {
  let s = '';
  for (let y = row; y < row + rows && y < buf.length; y++) s += buf.getLine(y)?.translateToString(true) ?? '';
  return s;
}

/** The whole scrollback as one letters-and-digits string, plus where each row starts in it. */
function bufferIndex(buf: IBuffer): { s: string; starts: number[] } {
  let s = '';
  const starts: number[] = [];
  for (let y = 0; y < buf.length; y++) {
    starts.push(s.length);
    s += alnum(buf.getLine(y)?.translateToString(true) ?? '');
  }
  return { s, starts };
}

/** The row whose text contains offset `off` (the last row starting at or before it; empty rows share their successor's start). */
function rowOf(starts: number[], off: number): number {
  let lo = 0;
  let hi = starts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (starts[mid] <= off) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

const promptMatches = (bufA: string, p: string): boolean => {
  const head = bufA.slice(0, 48);
  if (!head || !p) return false;
  if (head === p) return true;
  return head.length >= 6 && p.length >= 6 && (head.startsWith(p) || p.startsWith(head));
};

function locateChunks(term: Terminal, chunks: string[], afters: number[], exacts: boolean[]): LocateResult {
  const buf = term.buffer.active;
  const { s, starts } = bufferIndex(buf);
  let sawOlder = false;
  for (let ci = 0; ci < chunks.length; ci++) {
    const c = chunks[ci];
    if (c.length < 4) continue;
    const occ: number[] = [];
    for (let p = s.indexOf(c); p !== -1 && occ.length < 500; p = s.indexOf(c, p + c.length)) occ.push(p);
    if (!occ.length) continue;
    const pick = occ[occ.length - 1 - (afters[ci] ?? 0)];
    if (pick === undefined) {
      sawOlder = true;
      continue;
    }
    const row = rowOf(starts, pick);
    const end = rowOf(starts, pick + c.length - 1);
    return { ok: true, row, rows: Math.max(1, Math.min(10, end - row + 1)), context: Math.floor(term.rows * 0.25), approx: !exacts[ci] };
  }
  return { ok: false, reason: sawOlder ? OLDER : NOT_SHOWN };
}

/** Find a result's message in xterm's scrollback → the row to scroll to (and how many rows to flash). Pure reads of the buffer. */
export function locateInTerminal(term: Terminal, t: JumpTarget): LocateResult {
  const buf = term.buffer.active;
  if (buf.type !== 'normal') return { ok: false, reason: 'this terminal is on the alternate screen (a classic tmux session) — there is no scrollback to jump in' };
  if (t.kind === 'none') return { ok: false, reason: t.why };
  if (t.kind === 'text') return locateChunks(term, t.chunks, t.afters, t.chunks.map((_, i) => t.exacts[i]));
  // your own message: the shaded `❯` rows claude printed for it
  const msgs = findSentMessages(term);
  if (!msgs.length) return t.a ? locateChunks(term, [t.a], [t.sameAfter], [true]) : { ok: false, reason: OLDER }; // not claude's renderer — search for the text itself
  const hits = msgs.filter((m) => promptMatches(alnum(rowsText(buf, m.row, m.rows)), t.a));
  if (hits.length) {
    const m = hits[hits.length - 1 - t.sameAfter];
    return m ? { ok: true, row: m.row, rows: m.rows, context: 1, approx: false } : { ok: false, reason: OLDER };
  }
  // The text didn't match: a pasted block or an image is drawn as a placeholder. Count back from the newest message instead.
  const m = msgs[msgs.length - 1 - t.after];
  return m ? { ok: true, row: m.row, rows: m.rows, context: 1, approx: true } : { ok: false, reason: OLDER };
}

/** "Dec 3, 2:41 PM" / "2:41 PM" (today) from an ISO timestamp; '' if there isn't one. */
export function whenLabel(ts?: string | null): string {
  if (!ts) return '';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return '';
  const time = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}, ${time}`;
}
