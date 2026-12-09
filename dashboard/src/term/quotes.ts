import type { Terminal } from '@xterm/xterm';
import { toast } from '../ui/toast';
import { findSentMessages } from './messageNav';
import { alnum } from './searchModel';

// Quoting one chat in another (D44). Copy a passage in a chat (⌘C in its terminal or its copy-text panel) → loom records where it came from
// (POST /api/quotes; core/quotes.py finds it in that chat's transcript). Paste it into another chat → claude's prompt hook recognises the text when
// you send and tells the agent which chat/turn it came from and what was around it. grok/codex have no prompt hook, so for them the paste itself
// carries a one-line reference. The clipboard always holds just the text you selected — pasting anywhere else is unchanged.
//
// The browser keeps the last few copies (localStorage, so another loom tab sees them too) only to react at paste time: a toast saying the paste
// was recognised, and the reference line for grok/codex. The server is the source of truth for what the agent is told.

const KEY = 'loom.quotes';
const KEEP = 20;
const TTL_MS = 24 * 3600 * 1000; // same window as the server's QUOTE_TTL_S
const MIN_ALNUM = 12; // same as the server: shorter copies aren't recorded
const HINT_KEY = 'loom.quotes.hinted';

interface LocalQuote {
  chatId: string;
  title: string;
  a: string; // letters and digits of the copied text
  at: number;
  ref?: string; // the server's reference line (for agents without a prompt hook)
  turn?: number | null;
  found?: boolean;
}

function load(): LocalQuote[] {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) || '[]');
    return Array.isArray(v) ? v.filter((q) => q && Date.now() - q.at < TTL_MS) : [];
  } catch {
    return [];
  }
}

function save(qs: LocalQuote[]) {
  try {
    localStorage.setItem(KEY, JSON.stringify(qs.slice(-KEEP)));
  } catch {
    /* private mode / full — the paste toast just won't show */
  }
}

/** The user's `❯` messages that start after `row` — tells the server which turn a selection is in when the same text appears more than once
 *  (counted from the newest, as the terminal may have dropped its oldest scrollback). null when this renderer has no recognisable `❯` rows. */
export function promptsAfter(term: Terminal, row: number): number | null {
  const msgs = findSentMessages(term);
  if (!msgs.length) return null;
  return msgs.filter((m) => m.row > row).length;
}

/** Record a copy from chat `chatId` (fire and forget). `hint` = where it is: from the terminal, the `❯` count after it; from the copy-text panel,
 *  the exact transcript item. */
export function recordCopy(chatId: string, title: string, text: string, hint: { promptsAfter?: number | null; item?: number | null }) {
  const a = alnum(text);
  if (a.length < MIN_ALNUM) return;
  const qs = load().filter((q) => !(q.chatId === chatId && q.a === a));
  qs.push({ chatId, title, a, at: Date.now() });
  save(qs);
  fetch('/api/quotes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ chat_id: chatId, text, prompts_after: hint.promptsAfter ?? null, item: hint.item ?? null }),
  })
    .then((r) => (r.ok ? r.json() : null))
    .then((d) => {
      if (!d?.recorded) return;
      save(load().map((q) => (q.chatId === chatId && q.a === a ? { ...q, title: d.title || q.title, ref: d.ref, turn: d.turn, found: d.found } : q)));
    })
    .catch(() => {
      /* loom unreachable: the copy itself already worked */
    });
  let hinted = false;
  try {
    hinted = localStorage.getItem(HINT_KEY) === '1';
    localStorage.setItem(HINT_KEY, '1');
  } catch {
    /* ignore */
  }
  if (!hinted) toast('Copied. Paste it into another loom chat and its agent will know where it came from', { kind: 'info', ttl: 6000 });
}

/** The quote a paste into chat `chatId` is, if it is text copied from ANOTHER chat (the newest such copy). */
export function matchPaste(chatId: string, text: string): LocalQuote | null {
  const a = alnum(text);
  if (a.length < MIN_ALNUM) return null;
  const qs = load();
  for (let i = qs.length - 1; i >= 0; i--) {
    const q = qs[i];
    if (q.chatId !== chatId && a.includes(q.a)) return q;
  }
  return null;
}

/** What to tell the user when a paste is recognised. `hooked` = this chat's agent gets the context from loom's prompt hook (claude). */
export function pasteToast(q: LocalQuote, hooked: boolean) {
  const turn = q.turn ? ` (turn ${q.turn})` : '';
  toast(
    hooked
      ? `Quote from “${q.title}”${turn}: when you send, the agent is told where it came from`
      : `Quote from “${q.title}”${turn}: a reference line was added so the agent can look it up`,
    { kind: 'info', id: 'quote-paste' },
  );
}

/** grok/codex: the paste plus a line naming its source (they have no prompt hook). */
export function withReference(q: LocalQuote, text: string): string {
  const ref = q.ref ?? `[quoted from loom chat "${q.title.replace(/"/g, "'")}" (${q.chatId.slice(0, 8)}) — \`loom chats show ${q.chatId.slice(0, 8)}\` for the context]`;
  return `${text.replace(/\s+$/, '')}\n${ref}`;
}
