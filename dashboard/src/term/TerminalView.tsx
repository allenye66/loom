import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import { DevStackBar } from '../chat/ChatSidebar';
import { InlineRename, useRenameChat } from '../chat/InlineRename';
import { PrBadges } from '../components/PrBadges';
import { Spinner } from '../components/Spinner';
import { ServiceLogsPanel, useLogsPanel } from '../components/ServiceLogsPanel';
import { ArtifactsPanel } from '../artifacts/ArtifactsPanel';
import { useChatArtifacts } from '../artifacts/artifactsApi';
import { NotesPanel } from '../notes/NotesPanel';
import { useNote } from '../notes/notesStore';
import { STATUS_TONE, StatusPanel } from '../status/StatusPanel';
import { UsageChip } from '../usage/UsageChip';
import { MentionPicker } from './MentionPicker';
import { ReloadMenu, type ReloadAsk } from './ReloadMenu';
import { ShellMenu } from './ShellMenu';
import { BoardChip } from '../board/BoardButtons';
import { MuteButton, useChatMuted } from '../notify/mute';
import { usePrScout } from '../chat/usePrScout';
import { useBrief, type Task } from '../api';
import { createMessageNav, type JumpResult } from './messageNav';
import { captureReadingPosition, restoreReadingPosition } from './readingPosition';

// Drawer open-states (notes, status), remembered across chat switches / reloads (the whole
// terminal remounts per chat, so local state alone would reset them each time).
function usePersistedFlag(key: string) {
  const [on, setOn] = useState(() => {
    try {
      return localStorage.getItem(key) === '1';
    } catch {
      return false;
    }
  });
  const set = (v: boolean | ((p: boolean) => boolean)) =>
    setOn((prev) => {
      const next = typeof v === 'function' ? v(prev) : v;
      try {
        localStorage.setItem(key, next ? '1' : '0');
      } catch {
        /* private mode — drawer state just won't persist */
      }
      return next;
    });
  return [on, set] as const;
}

// Match the app palette (index.css @theme tokens) so the TUI feels native.
const THEME = {
  background: '#0a0c11',
  foreground: '#e7eaf3',
  cursor: '#8b7cf6',
  cursorAccent: '#0a0c11',
  selectionBackground: '#5a4fcf66',
};

/** Which server-side host backs a terminal session. `pty` = the smooth-scroll daemon
 *  (xterm owns scrollback; the only host loom starts); `tmux` = a still-live legacy classic
 *  fullscreen session. */
type TermBackend = 'pty' | 'tmux';

// Smooth wheel scroll over xterm's OWN scrollback (pty mode: xterm owns the
// buffer; there's no tmux to forward SGR wheel escapes to). Mouse-wheel notches
// glide over ~150ms instead of jumping N lines; trackpads skip this (the OS
// already gives momentum at high event frequency).
const SMOOTH_WHEEL_DURATION_MS = 150;

interface WheelAnimState {
  rafId: number | null;
  targetDelta: number; // remaining lines to scroll (signed)
  scrolledSoFar: number; // lines already applied this segment
  startTime: number;
}

function isMouseWheelEvent(deltaY: number, deltaMode: number): boolean {
  if (deltaMode === 1) return true; // explicit LINE mode = classic wheel
  return Math.abs(deltaY) >= 40; // big pixel delta per notch = wheel
}

function animateWheelScroll(
  term: { scrollLines: (n: number) => void; buffer?: any; rows?: number },
  deltaLines: number,
  state: WheelAnimState,
): void {
  if (deltaLines === 0) return;
  // Skip when the requested direction has no room (avoids pointless rAF loops
  // xterm would clamp to no-ops at the buffer edges). Direction-scoped so an
  // overshoot during easing never locks both directions.
  const buf = term.buffer?.active;
  if (buf && typeof buf.viewportY === 'number') {
    const rows = term.rows ?? 0;
    const atBottom = buf.viewportY >= buf.length - rows;
    const atTop = buf.viewportY <= 0;
    if (deltaLines > 0 && atBottom) return;
    if (deltaLines < 0 && atTop) return;
  }
  // Extend the target: remaining work + this new notch (accumulate rapid notches
  // into the in-flight animation and reset the easing clock).
  const remaining = state.targetDelta - state.scrolledSoFar;
  state.targetDelta = remaining + deltaLines;
  state.scrolledSoFar = 0;
  state.startTime = performance.now();
  if (state.rafId !== null) return; // already animating; picks up new target

  const step = (t: number) => {
    const progress = Math.min(1, (t - state.startTime) / SMOOTH_WHEEL_DURATION_MS);
    const eased = 1 - Math.pow(1 - progress, 3); // easeOutCubic
    const target = Math.round(state.targetDelta * eased);
    const delta = target - state.scrolledSoFar;
    if (delta !== 0) {
      term.scrollLines(delta);
      state.scrolledSoFar = target;
    }
    if (progress < 1) {
      state.rafId = requestAnimationFrame(step);
    } else {
      state.rafId = null;
      state.targetDelta = 0;
      state.scrolledSoFar = 0;
    }
  };
  state.rafId = requestAnimationFrame(step);
}

function cancelWheelAnim(wheelAnim: WheelAnimState | null): void {
  if (wheelAnim && wheelAnim.rafId !== null) {
    cancelAnimationFrame(wheelAnim.rafId);
    wheelAnim.rafId = null;
    wheelAnim.targetDelta = 0;
    wheelAnim.scrolledSoFar = 0;
  }
}

/** The transient note shown after a message jump (null = say nothing). */
function jumpNoteText(r: JumpResult): string | null {
  switch (r.kind) {
    case 'message':
      return `your message ${r.index}/${r.total}`;
    case 'oldest':
      return 'no older messages in scrollback';
    case 'none':
      return 'none of your messages in scrollback yet';
    case 'live':
      return r.moved ? 'back to live output' : null;
  }
}

function toolLine(t: any): string {
  const i = t?.input || {};
  const arg = i.command ?? i.file_path ?? i.pattern ?? i.path ?? '';
  return `→ ${t?.name ?? 'tool'}${arg ? ` ${typeof arg === 'string' ? arg : JSON.stringify(arg)}` : ''}`;
}

/** Read-only, fully selectable view of the conversation (from the saved transcript) — the
 *  workaround for the fullscreen TUI, where you can't drag-select across scroll. Open it,
 *  select any part across as much history as you want, ⌘C, close. */
function CopyTextPanel({ chatId, onClose }: { chatId: string; onClose: () => void }) {
  const { data: items, isLoading } = useQuery({
    queryKey: ['transcript', chatId],
    queryFn: () => fetch(`/api/chats/${chatId}/transcript`).then((r) => r.json()).then((d) => (d.items ?? []) as any[]),
    refetchOnWindowFocus: false,
  });
  return (
    <div className="absolute inset-0 z-10 bg-canvas flex flex-col">
      <div className="flex items-center gap-2 px-4 py-2 border-b border-edge bg-surface shrink-0">
        <span className="text-[11px] mono text-accent">conversation text — select any part &amp; ⌘C</span>
        <div className="flex-1" />
        <button onClick={onClose} className="text-xs px-2.5 py-1.5 rounded border border-edge text-muted hover:text-ink">
          close
        </button>
      </div>
      <div className="flex-1 overflow-auto thin-scroll px-5 py-4 text-[13px] leading-relaxed select-text">
        {isLoading && <div className="text-muted mono text-xs">loading…</div>}
        {!isLoading && (items?.length ?? 0) === 0 && (
          <div className="text-muted mono text-xs">no transcript yet — it fills in as turns complete.</div>
        )}
        {(items ?? []).map((it: any, i: number) =>
          it.kind === 'user' ? (
            <div key={i} className="my-3 whitespace-pre-wrap text-accent">{'› ' + (it.text || '')}</div>
          ) : it.kind === 'error' ? (
            <div key={i} className="my-3 whitespace-pre-wrap text-bad">{it.text}</div>
          ) : (
            <div key={i} className="my-3">
              {it.thinking && <div className="whitespace-pre-wrap text-muted/50 text-[12px] mb-1">{it.thinking}</div>}
              {(it.tools ?? []).map((t: any, j: number) => (
                <div key={j} className="whitespace-pre-wrap text-muted text-[12px]">{toolLine(t)}</div>
              ))}
              {it.text && <div className="whitespace-pre-wrap text-ink mt-1">{it.text}</div>}
            </div>
          ),
        )}
      </div>
    </div>
  );
}

// --- in-chat search: full-text over the reconstructed transcript (your messages, claude's
//     replies, thinking, and tool calls/results). Reuses the same /api/chats/:id/transcript
//     the copy panel loads (shared query cache). ---
function itemContent(it: any): string {
  const parts: string[] = [];
  if (it.text) parts.push(it.text);
  if (it.thinking) parts.push(it.thinking);
  for (const t of it.tools ?? []) {
    parts.push(toolLine(t));
    if (t.result) parts.push(String(t.result));
  }
  return parts.join('\n');
}

/** A ±ctx-char window around the FIRST match of `q` in `content` (whitespace-collapsed, with
 *  ellipses), plus how many times `q` occurs in the whole message. */
function makeSnippet(content: string, q: string, ctx = 100): { text: string; count: number } | null {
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

/** Render `text` with every (case-insensitive) occurrence of `q` wrapped in a highlight. */
function Highlighted({ text, q }: { text: string; q: string }) {
  if (!q) return <>{text}</>;
  const lower = text.toLowerCase();
  const ql = q.toLowerCase();
  const nodes: ReactNode[] = [];
  let i = 0;
  let key = 0;
  for (let idx = lower.indexOf(ql); idx !== -1; idx = lower.indexOf(ql, i)) {
    if (idx > i) nodes.push(text.slice(i, idx));
    nodes.push(
      <mark key={key++} className="bg-warn/30 text-ink rounded-[2px]">
        {text.slice(idx, idx + q.length)}
      </mark>,
    );
    i = idx + q.length;
  }
  if (i < text.length) nodes.push(text.slice(i));
  return <>{nodes}</>;
}

const ROLE = (kind: string): [string, string] =>
  kind === 'user' ? ['you', 'text-accent'] : kind === 'error' ? ['error', 'text-bad'] : ['claude', 'text-muted'];

/** Full-text search over a chat's transcript. Opens as an overlay (like the copy panel); each
 *  result is a role-labelled snippet with the keyword highlighted. Read-only + selectable. */
function SearchPanel({ chatId, onClose }: { chatId: string; onClose: () => void }) {
  const { data: items, isLoading } = useQuery({
    queryKey: ['transcript', chatId],
    queryFn: () =>
      fetch(`/api/chats/${chatId}/transcript`).then((r) => r.json()).then((d) => (d.items ?? []) as any[]),
    refetchOnWindowFocus: false,
  });
  const [q, setQ] = useState('');
  const query = q.trim();

  // Precompute each message's searchable text (and a lowercased copy) once per transcript load,
  // so per-keystroke filtering is just a substring test — stays instant on large transcripts.
  const contents = useMemo(() => (items ?? []).map((it) => itemContent(it)), [items]);
  const contentsLower = useMemo(() => contents.map((c) => c.toLowerCase()), [contents]);
  const results = useMemo(() => {
    const out: { it: any; snip: { text: string; count: number }; idx: number }[] = [];
    if (!query || !items) return out;
    const ql = query.toLowerCase();
    for (let idx = 0; idx < items.length; idx++) {
      if (contentsLower[idx].includes(ql)) {
        const snip = makeSnippet(contents[idx], query);
        if (snip) out.push({ it: items[idx], snip, idx });
      }
    }
    return out;
  }, [items, contents, contentsLower, query]);
  const totalMatches = results.reduce((n, r) => n + r.snip.count, 0);

  return (
    <div className="absolute inset-0 z-10 bg-canvas flex flex-col">
      <div className="flex items-center gap-2 px-4 py-2 border-b border-edge bg-surface shrink-0">
        <span className="text-[11px] mono text-accent shrink-0">🔍 search chat</span>
        <input
          autoFocus
          value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') onClose();
          }}
          placeholder="keywords…"
          className="flex-1 mono text-sm px-2.5 py-1 rounded bg-canvas border border-edge outline-none focus:border-accent"
        />
        {isLoading && (
          <span className="inline-flex items-center gap-1.5 text-[11px] mono text-muted shrink-0">
            <span className="inline-block w-3 h-3 rounded-full border-2 border-edge border-t-accent animate-spin" />
            loading…
          </span>
        )}
        {!isLoading && query && (
          <span className="text-[11px] mono text-muted shrink-0">
            {results.length} msg · {totalMatches} match{totalMatches === 1 ? '' : 'es'}
          </span>
        )}
        <button
          onClick={onClose}
          className="text-xs px-2.5 py-1.5 rounded border border-edge text-muted hover:text-ink shrink-0"
        >
          close
        </button>
      </div>
      <div className="flex-1 overflow-auto thin-scroll px-5 py-3 text-[12.5px] leading-relaxed select-text">
        {isLoading && (
          <div className="flex items-center justify-center gap-2 text-muted mono text-xs py-10">
            <span className="inline-block w-3.5 h-3.5 rounded-full border-2 border-edge border-t-accent animate-spin" />
            loading transcript…
          </div>
        )}
        {!isLoading && !query && (
          <div className="text-muted mono text-xs">
            Type keywords to search this chat{items && items.length ? ` (${items.length} messages)` : ''} — your
            messages, claude's replies, thinking, and tool calls/results.
          </div>
        )}
        {!isLoading && query && results.length === 0 && (
          <div className="text-muted mono text-xs">no matches for “{query}”</div>
        )}
        {results.map((r) => {
          const [label, color] = ROLE(r.it.kind);
          return (
            <div key={r.idx} className="py-2 border-b border-edge/40">
              <div className="flex items-center gap-2 mb-1">
                <span className={`text-[10px] mono uppercase tracking-wide ${color}`}>{label}</span>
                {r.snip.count > 1 && <span className="text-[10px] mono text-muted/60">{r.snip.count} matches</span>}
              </div>
              <div className="whitespace-pre-wrap break-words text-ink/90">
                <Highlighted text={r.snip.text} q={query} />
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/**
 * Terminal mode: the *real* interactive agent TUI (claude or grok), bridged from a
 * server-side PTY to xterm.js. No reimplementation — every slash command / permission
 * prompt is the CLI's own. Host (see loom/core/terminals.py): `pty` = a detached daemon,
 * inline renderer, xterm owns scrollback → native smooth scroll + select/copy. A legacy
 * `tmux` (classic) session that is still alive keeps its fullscreen-pinned host, with scroll
 * forwarded as SGR wheel events. Both outlive this tab and loom restarts, so a dropped
 * socket just reconnects to the running session. Wraps the conversation pane in loom's
 * shell (the `ChatSidebar` + dev-stack bar).
 */
export function TerminalView({
  resume,
  cwd,
  title,
  agent,
  onClose,
}: {
  resume?: string;
  cwd?: string;
  title?: string;
  agent?: 'claude' | 'grok' | 'codex';
  onClose: () => void;
}) {
  const holderRef = useRef<HTMLDivElement>(null);
  const chatMuted = useChatMuted(resume);
  usePrScout(resume); // while you're on this chat: look for PRs the transcript scraper missed
  // `@@` chat-mention picker (MentionPicker): it sees every keystroke via mentionRef and types back via inputSendRef.
  const mentionRef = useRef<((d: string) => boolean) | null>(null);
  const inputSendRef = useRef<((data: string) => void) | null>(null);
  const renameChat = useRenameChat();
  const [renaming, setRenaming] = useState(false); // header title is being edited in place
  // Which host backs this session — reported by the server on WS open (always pty, except a
  // still-live legacy tmux session). Gates the header's message-jump controls; the live
  // wheel/snapshot branching uses the effect-local mirror below.
  const [backend, setBackend] = useState<TermBackend | null>(null);
  const [liveAgent, setLiveAgent] = useState<'claude' | 'grok' | 'codex' | null>(agent ?? null);
  // True until the agent's first output (or an exit / error / disconnect) — a freshly launched CLI
  // takes a few seconds to print anything, and the pane would otherwise sit blank.
  const [booting, setBooting] = useState(true);
  const qc = useQueryClient();

  // Dev-stack parity: map this worktree (cwd) to its loom task for the FE/BE + start/stop strip.
  const { data: tasks } = useQuery({
    queryKey: ['tasks'],
    queryFn: () => fetch('/api/tasks').then((r) => r.json()).then((d) => d.tasks as Task[]),
    refetchInterval: 4000,
  });
  const task = tasks?.find(
    (t) => t.worktree_path && (cwd === t.worktree_path || (cwd?.startsWith(t.worktree_path + '/') ?? false)),
  );
  // Live service/test logs drawer (shared open/kind state with DevStackBar).
  const logsPanel = useLogsPanel(task?.id);

  // The chat's branch + auto-detected PRs (from the transcript's pr-link records), with live
  // GitHub merge status (open / tests passing / ready to merge / error / merged …).
  const { data: chatMeta } = useQuery({
    queryKey: ['chat-meta', resume],
    queryFn: () => fetch(`/api/chats/${resume}`).then((r) => r.json()).then((d) => d.chat),
    enabled: !!resume,
    refetchInterval: 30000,
  });

  // Drag an image in → save it server-side and type its path into claude's input (mirrors a
  // native terminal's image drop). xterm has no file-drop handling, so we do it on the wrapper.
  const [dragOver, setDragOver] = useState(false);
  const [showText, setShowText] = useState(false); // selectable transcript panel (copy workaround)
  const [showSearch, setShowSearch] = useState(false); // full-text search over the transcript
  // Jump between the messages you sent (term/messageNav.ts). The effect owns the xterm instance,
  // so it publishes the jump function here for the header buttons.
  const jumpRef = useRef<((dir: -1 | 1) => void) | null>(null);
  // ↻ menu (redraw / restart the agent): the actions live in the terminal effect (they need the socket and xterm).
  const reloadRef = useRef<{ redraw: () => void; restart: (force: boolean) => void } | null>(null);
  const [reloadOpen, setReloadOpen] = useState(false);
  const [reloadAsk, setReloadAsk] = useState<ReloadAsk | null>(null); // the server refused a restart: what it would cost
  const [dupHint, setDupHint] = useState(false); // a width change since the agent started: claude re-printed its last answer, leaving a duplicate
  const [scrolledUp, setScrolledUp] = useState(false); // viewport above live output → ↓ is useful
  const [jumpNote, setJumpNote] = useState<{ text: string; id: number } | null>(null);

  // Per-chat notes drawer (localStorage-backed via notesStore). `note` drives the header dot.
  const [notesOpen, setNotesOpen] = usePersistedFlag('loom.notesPanelOpen');
  const note = useNote(resume);
  // Status brief drawer, docked above notes. Open → the server keeps the brief fresh (turn end /
  // 10 min of new work); closed → the header dot just reads the cached brief.
  const [statusOpen, setStatusOpen] = usePersistedFlag('loom.statusPanelOpen');
  const { data: brief } = useBrief(resume, statusOpen);
  // Artifacts drawer (HTML reports, published artifacts/docs, decks…) — the header badge reads the cached list.
  const [artifactsOpen, setArtifactsOpen] = usePersistedFlag('loom.artifactsPanelOpen');
  const { data: artifactList } = useChatArtifacts(resume, false);
  const nArtifacts = artifactList?.length ?? 0;
  const briefTone = brief?.brief ? STATUS_TONE[brief.brief.status]?.dot : undefined;

  useEffect(() => {
    const term = new Terminal({
      fontFamily: "ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace",
      fontSize: 13,
      cursorBlink: true,
      scrollback: 50000,
      theme: THEME,
      allowProposedApi: true, // registerDecoration — highlights the message a jump lands on
      // Clickable links (OSC 8 hyperlinks — the PR / artifact URLs claude prints). xterm's default asks a blocking
      // confirm("Do you want to navigate to …? WARNING: This link could potentially be dangerous") on EVERY click, because a link's visible text
      // can differ from its target. Open http(s) links straight away in a new tab with no opener (the tab shows the real URL), and put the real target in
      // the pane's tooltip while hovering so you can see where a click goes first. Anything that isn't http(s) is ignored.
      linkHandler: {
        allowNonHttpProtocols: false,
        activate: (_e, uri) => {
          if (/^https?:\/\//i.test(uri)) window.open(uri, '_blank', 'noopener,noreferrer');
        },
        hover: (_e, uri) => {
          if (holderRef.current) holderRef.current.title = uri;
        },
        leave: () => {
          if (holderRef.current) holderRef.current.title = '';
        },
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(holderRef.current!);
    term.focus();

    let ws: WebSocket | null = null;
    let disposed = false;
    let pingTimer: number | undefined;
    let retry = 0;
    let connectedOnce = false; // a later attach is a RECONNECT (see the server's archived-chat rule)
    let lastCols = 0; // the width the agent was last told (a change is what makes claude re-print)
    let lastSentDims = ''; // last "COLSxROWS" sent — dedup redundant resizes (each is a SIGWINCH → full re-render)
    // Which host backs this session — the server says in its `backend` control frame.
    // Branches the wheel path: tmux owns the screen (forward SGR wheel events), pty gives
    // xterm its own scrollback (scroll locally). Default pty = the server's default.
    let liveBackend: TermBackend = 'pty';
    let sessionAgent: 'claude' | 'grok' | 'codex' = agent === 'grok' || agent === 'codex' ? agent : 'claude';
    // Persistent streaming UTF-8 decoder. claude's TUI is mostly box-drawing/Unicode; a multibyte
    // char split across two WS frames would decode to U+FFFD if each frame were decoded on its own.
    // decode(…, {stream:true}) carries the partial bytes into the next frame; flushed on reconnect
    // (below) so stale bytes from a dead socket can't splice onto the new stream.
    const dec = new TextDecoder('utf-8');
    const send = (o: unknown) => {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(o));
    };
    // After a resize settles (or a tmux scroll), ask the server for a clean repaint — tmux
    // answers with a refresh-client redraw, pty with a settled snapshot bracket (below).
    // Self-heals display tearing without a manual browser refresh.
    let repaintTimer: number | undefined;
    const scheduleRepaint = () => {
      window.clearTimeout(repaintTimer);
      repaintTimer = window.setTimeout(() => send({ type: 'repaint' }), 200);
    };
    // Send a resize only when the dims actually changed and aren't degenerate. Each resize is a
    // SIGWINCH → full Ink re-render, so redundant ones cause flashes/tearing; a <20col / <5row size
    // (collapsed/hidden pane) makes claude reflow to a few columns and corrupts the TUI, so drop it.
    const sendResize = (cols: number, rows: number) => {
      if (cols < 20 || rows < 5) return;
      const k = `${cols}x${rows}`;
      // Not attached yet (first fit, or mid-reconnect): the attach frame carries the size, and the
      // server repaints a newcomer itself — a resize+repaint here would just double that snapshot.
      if (k === lastSentDims || ws?.readyState !== WebSocket.OPEN) return;
      // claude answers a width change by re-printing its last answer and leaving the old copy above it (verified with real claude, +40–80 lines per
      // resize; a redraw can't remove it, only a restart can) — so flag ↻ once the width has changed on a session that has something on screen.
      if (cols !== lastCols && liveBackend === 'pty' && sessionAgent === 'claude' && term.buffer.active.length > term.rows) setDupHint(true);
      lastCols = cols;
      lastSentDims = k;
      send({ type: 'resize', cols, rows });
      scheduleRepaint();
    };

    // Snapshot bracketing (pty backend): between snapshot-start and snapshot-end, buffer
    // binary frames instead of writing them live, then apply all at once — reset + one
    // write, so the settled snapshot atomically REPLACES the screen and scrollback (the
    // payload is the full authoritative state; writing it on top would duplicate history).
    let snapBuffering = false;
    let snapBuf: Uint8Array[] = [];
    let snapTimer: number | undefined;
    const resetSnap = () => {
      snapBuffering = false;
      snapBuf = [];
      if (snapTimer) {
        window.clearTimeout(snapTimer);
        snapTimer = undefined;
      }
    };

    const wheelAnim: WheelAnimState = { rafId: null, targetDelta: 0, scrolledSoFar: 0, startTime: 0 };

    // Jump between the messages you sent (⌘↑ older / ⌘↓ newer, or the header buttons). Reads
    // xterm's own scrollback, so it needs the pty host + claude's inline renderer; tmux (classic)
    // has no local scrollback, and grok/codex rendering isn't recognized — keys pass through there.
    const nav = createMessageNav(term, () => cancelWheelAnim(wheelAnim));
    const canJump = () => liveBackend === 'pty' && sessionAgent === 'claude';
    const jump = (dir: -1 | 1) => {
      if (!canJump()) return;
      const text = jumpNoteText(nav.step(dir));
      if (text) setJumpNote({ text, id: Date.now() });
    };
    jumpRef.current = (dir) => {
      jump(dir);
      term.focus(); // back to the terminal so ⌘↑/⌘↓ and typing keep working after a click
    };
    // Undo in claude's input box: ⌘Z (and Ctrl+Z — which would otherwise SUSPEND the agent) send
    // Ctrl+_, claude's own input-undo (verified on 2.1.328: word-granular, and it restores text
    // deleted with Backspace; redo doesn't exist). Its first step is sometimes a no-op, so if the
    // visible screen didn't change we press it once more (max 2 retries).
    const screenSig = () => {
      const b = term.buffer.active;
      const rows: string[] = [];
      for (let i = Math.max(0, b.length - term.rows); i < b.length; i++) rows.push(b.getLine(i)?.translateToString(true) ?? '');
      return rows.join('\n');
    };
    const undoInput = () => {
      const before = screenSig();
      send({ type: 'input', data: '\x1f' });
      let tries = 0;
      const check = () => {
        if (tries++ >= 2 || screenSig() !== before) return;
        send({ type: 'input', data: '\x1f' });
        window.setTimeout(check, 160);
      };
      window.setTimeout(check, 160);
    };
    term.attachCustomKeyEventHandler((e) => {
      if (e.type === 'keydown' && (e.key === 'z' || e.key === 'Z') && !e.altKey && !e.shiftKey && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        undoInput();
        return false; // never forward ⌘Z / Ctrl+Z (Ctrl+Z = SIGTSTP) to the agent
      }
      const arrow = e.key === 'ArrowUp' || e.key === 'ArrowDown';
      if (!arrow || e.altKey || !(e.metaKey || (e.ctrlKey && e.shiftKey)) || !canJump()) return true;
      if (e.type === 'keydown') {
        e.preventDefault();
        jump(e.key === 'ArrowUp' ? -1 : 1);
      }
      return false; // never forward the chord to the agent
    });
    const onScroll = term.onScroll(() => {
      const b = term.buffer.active;
      setScrolledUp(b.viewportY < b.baseY);
    });

    // ↻ redraw: re-measure, force the pty's size back in sync with what xterm really is, and repaint (the resize schedules a
    // settled snapshot). ↻ restart: ask the server to relaunch the agent at this size — it refuses (reload-blocked) if that
    // would cut a turn or drop unsent text, and the menu then asks before sending force.
    const redraw = () => {
      try {
        fit.fit();
      } catch {
        /* container not measured yet */
      }
      lastSentDims = '';
      sendResize(term.cols, term.rows);
      term.focus();
    };
    reloadRef.current = {
      redraw,
      restart: (force) => send({ type: 'reload', cols: term.cols, rows: term.rows, force }),
    };

    let sawOutput = false;
    const connect = () => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      ws = new WebSocket(`${proto}://${location.host}/api/ws/term`);
      ws.binaryType = 'arraybuffer';
      ws.onopen = () => {
        retry = 0;
        // First frame carries the chat id + cwd + initial size + agent; the server
        // (re)attaches the session and replays its recent output.
        // `reconnect`: the server won't relaunch an archived chat's stopped agent for a reconnect
        // (e.g. after a loom restart) — only for an explicit open.
        send({ chat_id: resume, cwd, cols: term.cols, rows: term.rows, agent, reconnect: connectedOnce });
        connectedOnce = true;
        lastSentDims = `${term.cols}x${term.rows}`; // session is (re)attached at this size — seed the dedup
        lastCols = term.cols;
        pingTimer = window.setInterval(() => send({ type: 'ping' }), 25000);
      };
      ws.onmessage = (ev) => {
        if (typeof ev.data === 'string') {
          try {
            const m = JSON.parse(ev.data);
            if (m.type === 'backend') {
              liveBackend = m.backend === 'tmux' ? 'tmux' : 'pty';
              setBackend(liveBackend);
              if (m.agent === 'claude' || m.agent === 'grok' || m.agent === 'codex') {
                sessionAgent = m.agent;
                setLiveAgent(m.agent);
              }
            } else if (m.type === 'reloading') {
              // The agent is being restarted (from this tab or another): drop the old screen — its text was wrapped at an old
              // width — and wait for the new agent's output.
              resetSnap();
              dec.decode(new Uint8Array());
              term.reset();
              nav.reset();
              sawOutput = false;
              setBooting(true);
              setReloadAsk(null);
              setReloadOpen(false);
              setDupHint(false); // a fresh agent has printed everything at this width
              lastSentDims = `${term.cols}x${term.rows}`;
              lastCols = term.cols;
            } else if (m.type === 'reload-blocked') {
              if (m.unsupported) {
                redraw(); // a legacy tmux session has nothing to restart — the best we can do is repaint
                setReloadOpen(false);
              } else {
                setReloadAsk({ working: !!m.working, draft: !!m.draft });
              }
            } else if (m.type === 'exit') {
              setBooting(false);
              term.write(`\r\n\x1b[2m[${sessionAgent} exited — ↻ in the header restarts it]\x1b[0m\r\n`);
            } else if (m.type === 'error') {
              setBooting(false);
              term.write(`\r\n\x1b[31m[loom] ${m.message}\x1b[0m\r\n`);
            } else if (m.type === 'snapshot-start') {
              // Begin buffering; a 3s fallback returns to live if end never arrives.
              snapBuffering = true;
              snapBuf = [];
              if (snapTimer) window.clearTimeout(snapTimer);
              snapTimer = window.setTimeout(resetSnap, 3000);
            } else if (m.type === 'snapshot-end') {
              let total = 0;
              for (const c of snapBuf) total += c.length;
              const combined = new Uint8Array(total);
              let off = 0;
              for (const c of snapBuf) {
                combined.set(c, off);
                off += c.length;
              }
              // Reset first: the snapshot is the FULL authoritative state (for inline
              // content it includes the scrollback history), so it must replace the
              // buffer, not append — and a reset also clears any stale alt-screen mode
              // left by a previous host. Decode with a FRESH
              // (non-streaming) decoder so partial-UTF-8 state can't leak between the
              // live stream and the snapshot; flush the shared decoder too.
              // A reader scrolled up into history keeps their place instead of being dropped at
              // live output by the reset (readingPosition.ts).
              const reading = captureReadingPosition(term);
              term.reset();
              nav.reset();
              term.write(new TextDecoder('utf-8').decode(combined), () => {
                if (reading) restoreReadingPosition(term, reading);
              });
              dec.decode(new Uint8Array());
              resetSnap();
            } else if (m.type === 'pong') {
              /* keepalive */
            }
          } catch {
            /* ignore malformed control frame */
          }
        } else {
          const arr = new Uint8Array(ev.data as ArrayBuffer);
          if (!sawOutput && arr.length) {
            sawOutput = true;
            setBooting(false);
            // The chat is attached now — a task's brand-new chat only gets its sidebar row from here.
            qc.invalidateQueries({ queryKey: ['chats'] });
          }
          if (snapBuffering) {
            snapBuf.push(arr); // hold until snapshot-end
            return;
          }
          term.write(dec.decode(arr, { stream: true }));
        }
      };
      ws.onclose = () => {
        window.clearInterval(pingTimer);
        dec.decode(new Uint8Array()); // flush partial multibyte so it can't splice onto the reconnect stream
        resetSnap(); // a snapshot mid-flight on a dying socket must not swallow the reconnect stream
        if (disposed) return;
        setBooting(false); // the "reconnecting…" line below is more useful than a spinner
        // The session host keeps claude running across loom restarts / network blips — reconnect.
        retry += 1;
        term.write('\r\n\x1b[2m[disconnected — reconnecting…]\x1b[0m\r\n');
        window.setTimeout(() => {
          if (!disposed) connect();
        }, Math.min(1000 * retry, 4000));
      };
      ws.onerror = () => {
        try {
          ws?.close();
        } catch {
          /* already closing */
        }
      };
    };

    // Defer the FIRST fit + connect until BOTH (a) fonts are loaded and (b) the flex container has
    // real layout. xterm measures cell width at open, so a not-yet-loaded font gives a wrong width
    // (chars overlap/stagger); and fitting before layout reports a wrong `cols`. That first `cols`
    // is what creates the session (and launches claude) at the wrong width → claude's input
    // line then wraps at the wrong column (the "text jumps to the next row / garbles" bug). The
    // ResizeObserver below still catches any later size changes.
    const firstFit = () => {
      if (disposed) return;
      const el = holderRef.current;
      if (el && (el.offsetWidth === 0 || el.offsetHeight === 0)) {
        requestAnimationFrame(firstFit); // hidden/zero-size — a fit here mis-sizes the session; wait a frame
        return;
      }
      try {
        fit.fit();
      } catch {
        /* container not measured yet */
      }
      connect();
    };
    Promise.resolve(document.fonts?.ready).then(() => requestAnimationFrame(firstFit));

    // Wheel handling branches on the session's host:
    //  • tmux: tmux owns the screen (xterm only sees its alt buffer), so translate the wheel
    //    into tmux SGR mouse-wheel events ourselves and return false (the xterm<->tmux
    //    mouse-mode handshake is flaky). Accumulate pixels → one notch per SCROLL_STEP_PX so
    //    trackpad momentum floods don't fly through the buffer.
    //  • pty: xterm owns a real scrollback — glide mouse-wheel notches over it (150ms ease);
    //    trackpads return true and use xterm's native scroll (OS momentum is already smooth).
    const SCROLL_STEP_PX = 40; // px of wheel travel per tmux scroll notch — lower = more sensitive
    const MAX_NOTCHES_PER_EVENT = 6; // cap per DOM wheel event so a fast flick still can't flood tmux
    let wheelAccum = 0;
    term.attachCustomWheelEventHandler((e) => {
      // Forward the wheel as SGR mouse events whenever the SERVER-SIDE app owns the screen and
      // xterm has no local scrollback to move:
      //  • tmux: always (tmux is fullscreen-pinned, xterm only ever sees its alt buffer).
      //  • pty + alt-screen: claude 2.x runs as a fullscreen alt-screen TUI (\x1b[?1049h → no
      //    xterm scrollback). It enables mouse tracking (?1000/1002/1003/1006h), so forwarding the
      //    wheel makes claude scroll its OWN conversation — the only thing that CAN scroll there.
      // Otherwise (pty inline / main buffer): xterm owns a real scrollback — glide over it locally.
      const appOwnsScreen = liveBackend === 'tmux' || term.buffer?.active?.type === 'alternate';
      if (appOwnsScreen) {
        const px = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaMode === 2 ? e.deltaY * 800 : e.deltaY;
        if (!px) return false; // ignore horizontal / zero-delta
        if (wheelAccum !== 0 && Math.sign(px) !== Math.sign(wheelAccum)) wheelAccum = 0; // snappy reversals
        wheelAccum += px;
        const notches = Math.trunc(wheelAccum / SCROLL_STEP_PX);
        if (notches !== 0) {
          wheelAccum -= notches * SCROLL_STEP_PX;
          const seq = notches < 0 ? '\x1b[<64;1;1M' : '\x1b[<65;1;1M'; // SGR wheel up / down
          for (let i = 0; i < Math.min(Math.abs(notches), MAX_NOTCHES_PER_EVENT); i++) send({ type: 'input', data: seq });
          if (liveBackend === 'tmux') scheduleRepaint(); // tmux needs a repaint nudge; claude redraws itself
        }
        return false;
      }
      // pty inline: scroll xterm's own buffer. Return false so xterm does NOT also apply its
      // default wheel handling (we own the motion); trackpads fall through to native.
      if (isMouseWheelEvent(e.deltaY, e.deltaMode)) {
        const lineHeight =
          term.rows && holderRef.current?.offsetHeight ? holderRef.current.offsetHeight / term.rows : 17;
        const lines = e.deltaMode === 1 ? Math.round(e.deltaY) : Math.round(e.deltaY / lineHeight);
        animateWheelScroll(term, lines, wheelAnim);
        return false;
      }
      return true; // trackpad, inline → native xterm scroll (OS momentum)
    });

    inputSendRef.current = (data) => send({ type: 'input', data });
    const onData = term.onData((d) => {
      // A keystroke/paste returns a scrolled-up user to live content (what a native terminal does)
      // — xterm does that itself (scrollOnUserInput), and ONLY for real user input. onData also
      // carries terminal-generated reports, e.g. the focus-in `\x1b[I` claude enables (DECSET 1004)
      // that fires on every return to the tab, so snapping here on any data threw a scrolled-up
      // reader to the bottom. Just stop an in-flight wheel glide, else its next frame yanks the
      // view back up after xterm's snap.
      cancelWheelAnim(wheelAnim);
      // Debug aid for paste truncation: log large inputs (likely pastes) so it's easy to see
      // the full byte count actually leaving the browser. Filter the console by "loom-term".
      if (d.length > 64) console.debug(`[loom-term] input ${d.length} bytes:`, JSON.stringify(d.slice(0, 60)) + (d.length > 60 ? '…' : ''));
      if (mentionRef.current?.(d)) return; // consumed by the @@ picker
      send({ type: 'input', data: d });
    });
    const onResize = term.onResize(({ cols, rows }) => sendResize(cols, rows));
    // Coalesce refits to the FINAL stable size. Dragging fires resize continuously; re-fitting per
    // tick (→ SIGWINCH → full re-render) tears the TUI. A single rAF still fires before the next
    // observer tick mid-drag (rAF → Style → Layout → ResizeObserver → Paint), so use TWO frames —
    // that guarantees one fit at the settled dims. On TOP of that, a trailing timeout re-fit handles
    // one-shot window-manager snaps (Rectangle "left half", macOS tiling, etc.): those resize the
    // window in a single jump, so the observer fires once and the rAF fit can run before the browser
    // has settled the new box — leaving the terminal "stuck" at the old width with no follow-up event
    // to correct it. The settle pass re-fits once the layout is stable.
    let fitRaf1 = 0;
    let fitRaf2 = 0;
    let fitSettle: number | undefined;
    // fit() → onResize → sendResize, which schedules the repaint only if the dims really changed:
    // for pty the repaint is a full-snapshot reset, far too heavy (and scroll-losing) to fire on a
    // no-op refit like the one on every return to the tab. A real resize reflows the scrollback
    // (claude's full-width prompt rows and rules re-wrap), shifting a scrolled-up view — re-anchor it.
    // Next frame: xterm scrolls relative to its DOM scroll position, which only catches up with the
    // resize in the refresh frame fit() just queued (ours runs after it).
    const doFit = () => {
      const dims = `${term.cols}x${term.rows}`;
      const reading = captureReadingPosition(term);
      try {
        fit.fit();
      } catch {
        /* mid-teardown */
      }
      if (reading && `${term.cols}x${term.rows}` !== dims)
        requestAnimationFrame(() => {
          if (!disposed) restoreReadingPosition(term, reading);
        });
    };
    const scheduleFit = () => {
      cancelAnimationFrame(fitRaf1);
      cancelAnimationFrame(fitRaf2);
      window.clearTimeout(fitSettle);
      fitRaf1 = requestAnimationFrame(() => {
        fitRaf2 = requestAnimationFrame(doFit);
      });
      fitSettle = window.setTimeout(doFit, 220); // settle pass for instant window-manager resizes
    };
    const ro = new ResizeObserver(scheduleFit);
    if (holderRef.current) ro.observe(holderRef.current);
    // A window-manager snap resizes the whole window at once; the window 'resize' event is the most
    // reliable signal for it (an element ResizeObserver can miss/mis-time a one-shot change).
    window.addEventListener('resize', scheduleFit);
    // Re-fit when the tab becomes visible again — a resize while it was hidden (rAF paused/throttled)
    // would otherwise leave the terminal at the wrong size until the next event.
    const onVisible = () => {
      if (document.visibilityState === 'visible') scheduleFit();
    };
    document.addEventListener('visibilitychange', onVisible);

    // File drop → save server-side + type the path into claude (mirrors a native terminal's drag).
    // Works for ANY file claude can read from a path — images, PDFs, CSVs, etc. Native CAPTURE-phase
    // listeners so xterm's inner elements can't swallow the drop before us. Logged under "loom-term".
    const holderEl = holderRef.current;
    const onDragOverFiles = (e: DragEvent) => {
      if (Array.from(e.dataTransfer?.types || []).includes('Files')) {
        e.preventDefault();
        setDragOver(true);
      }
    };
    const onDragLeaveFiles = () => setDragOver(false);
    const onDropFiles = (e: DragEvent) => {
      const files = Array.from(e.dataTransfer?.files || []);
      console.debug(`[loom-term] drop: ${files.length} file(s)`);
      if (!files.length) return;
      e.preventDefault();
      e.stopPropagation();
      setDragOver(false);
      if (!resume) return;
      for (const f of files) {
        const reader = new FileReader();
        reader.onload = () => {
          const data = (reader.result as string).split(',')[1] || '';
          fetch(`/api/terminals/${resume}/upload`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ data, name: f.name }),
          })
            .then((resp) => console.debug(`[loom-term] file "${f.name}" -> ${resp.ok ? 'ok (path typed into claude)' : 'FAILED ' + resp.status}`))
            .catch((err) => console.debug('[loom-term] upload error', err));
        };
        reader.readAsDataURL(f);
      }
    };
    holderEl?.addEventListener('dragover', onDragOverFiles, true);
    holderEl?.addEventListener('dragleave', onDragLeaveFiles, true);
    holderEl?.addEventListener('drop', onDropFiles, true);

    return () => {
      disposed = true;
      window.clearInterval(pingTimer);
      cancelAnimationFrame(fitRaf1);
      cancelAnimationFrame(fitRaf2);
      window.clearTimeout(fitSettle);
      window.removeEventListener('resize', scheduleFit);
      document.removeEventListener('visibilitychange', onVisible);
      window.clearTimeout(repaintTimer);
      resetSnap();
      if (wheelAnim.rafId !== null) cancelAnimationFrame(wheelAnim.rafId);
      holderEl?.removeEventListener('dragover', onDragOverFiles, true);
      holderEl?.removeEventListener('dragleave', onDragLeaveFiles, true);
      holderEl?.removeEventListener('drop', onDropFiles, true);
      ro.disconnect();
      onData.dispose();
      onResize.dispose();
      onScroll.dispose();
      nav.dispose();
      jumpRef.current = null;
      try {
        ws?.close();
      } catch {
        /* already closed */
      }
      term.dispose();
    };
  }, [resume, cwd, agent]);

  return (
    <div className="flex-1 flex flex-col min-w-0 relative bg-canvas h-full">
        <header className="border-b border-edge px-5 h-12 flex items-center justify-between shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <span className="text-[10.5px] mono px-2 py-0.5 rounded-full border border-accent-dim text-accent shrink-0">
              ❯ terminal
            </span>
            {renaming && resume ? (
              <InlineRename
                value={title ?? ''}
                onCommit={(name) => { renameChat(resume, name); setRenaming(false); }}
                onCancel={() => setRenaming(false)}
                className="mono text-sm text-ink w-64 max-w-full"
              />
            ) : (
              <span
                onDoubleClick={resume ? () => setRenaming(true) : undefined}
                title={resume ? 'double-click to rename' : undefined}
                className="mono text-sm text-ink truncate"
              >
                {title ?? liveAgent ?? 'session'}
              </span>
            )}
            {liveAgent && (
              <span className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted shrink-0">
                {liveAgent}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <UsageChip />
            {resume && (
              <button
                onClick={() => setStatusOpen((v) => !v)}
                title={
                  brief?.brief
                    ? `status: ${brief.brief.status} — ${brief.brief.reason}`
                    : 'status brief: what this agent is doing, written by Haiku from the transcript'
                }
                className={`text-[11px] mono border rounded px-2 py-0.5 shrink-0 inline-flex items-center gap-1.5 ${
                  statusOpen ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'
                }`}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full ${
                    brief?.running ? 'bg-accent animate-pulse' : (briefTone ?? 'bg-muted/40')
                  }`}
                />
                status
              </button>
            )}
            {resume && (
              <button
                onClick={() => setArtifactsOpen((v) => !v)}
                title={`artifacts${nArtifacts ? ` (${nArtifacts})` : ''}: HTML reports, published claude.ai artifacts and docs, decks and links this chat produced`}
                className={`text-[11px] mono border rounded px-2 py-0.5 shrink-0 inline-flex items-center gap-1.5 ${
                  artifactsOpen ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'
                }`}
              >
                <span className={nArtifacts ? 'text-accent' : 'text-muted/60'}>▦</span>
                {nArtifacts > 0 && <span className="leading-none">{nArtifacts}</span>}
              </button>
            )}
            {resume && (
              <button
                onClick={() => setNotesOpen((v) => !v)}
                title="notes for this chat (saved to this browser)"
                className={`text-[11px] mono border rounded px-2 py-0.5 shrink-0 inline-flex items-center gap-1.5 ${
                  notesOpen ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'
                }`}
              >
                <span className={`w-1.5 h-1.5 rounded-full ${note ? 'bg-accent' : 'bg-muted/40'}`} />
                notes
              </button>
            )}
            {backend === 'pty' && (liveAgent ?? 'claude') === 'claude' && (
              <div className="inline-flex shrink-0 rounded border border-edge text-[11px] mono overflow-hidden">
                <button
                  onClick={() => jumpRef.current?.(-1)}
                  title="jump to your most recent message (⌘↑) — press again for older ones"
                  className="px-2 py-0.5 text-muted hover:text-ink hover:bg-surface-2"
                >
                  ↑ my msg
                </button>
                <button
                  onClick={() => jumpRef.current?.(1)}
                  disabled={!scrolledUp}
                  title="newer message, then back to live output (⌘↓)"
                  className="px-1.5 py-0.5 border-l border-edge text-muted hover:text-ink hover:bg-surface-2 disabled:opacity-40 disabled:pointer-events-none"
                >
                  ↓
                </button>
              </div>
            )}
            {resume && (
              <button
                onClick={() => {
                  setShowText(false);
                  setShowSearch((v) => !v);
                }}
                title="search this chat's messages (full transcript: you, claude, thinking, tool calls & results)"
                className={`text-[11px] mono border rounded px-2 py-0.5 shrink-0 ${
                  showSearch ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'
                }`}
              >
                search
              </button>
            )}
            <button
              onClick={() => {
                setShowSearch(false);
                setShowText((v) => !v);
              }}
              title="view the conversation as selectable text — copy any part (the fullscreen TUI can't drag-select across scroll)"
              className="text-[11px] mono text-muted hover:text-ink border border-edge rounded px-2 py-0.5 shrink-0"
            >
              copy text
            </button>
            <ShellMenu cwd={cwd} />
            {resume && <MuteButton id={resume} muted={chatMuted} />}
            <ReloadMenu
              agent={liveAgent ?? agent ?? 'claude'}
              open={reloadOpen}
              setOpen={setReloadOpen}
              ask={reloadAsk}
              hint={dupHint}
              clearAsk={() => setReloadAsk(null)}
              onRedraw={() => reloadRef.current?.redraw()}
              onRestart={(force) => reloadRef.current?.restart(force)}
            />
            <button
              onClick={onClose}
              title="detach (the session keeps running)"
              className="text-muted hover:text-ink text-lg leading-none px-2"
            >
              ✕
            </button>
          </div>
        </header>

        {chatMeta && (

          <div className="border-b border-edge bg-surface-2/30 px-5 py-1.5 flex flex-wrap items-center gap-2 text-[11px] mono shrink-0">
            {chatMeta.branch && <span className="px-2 py-0.5 rounded border border-edge text-muted">⎇ {chatMeta.branch}</span>}
            <PrBadges sid={resume} prs={chatMeta.prs ?? []} repo={chatMeta.pr_repo} />
            <BoardChip chatId={resume} />
          </div>
        )}

        {task && (
          <DevStackBar
            task={task}
            logsOpen={logsPanel.open}
            onToggleLogs={() => logsPanel.setOpen((v) => !v)}
          />
        )}

        <div className="flex-1 min-h-0 flex">
          <div className="relative flex-1 min-w-0 flex">
            <div
              ref={holderRef}
              className={`flex-1 min-w-0 px-2 py-1.5 overflow-hidden ${dragOver ? 'ring-2 ring-inset ring-accent-dim' : ''}`}
            />
            {booting && (
              <div className="loom-delayed-fade pointer-events-none absolute inset-0 flex items-center justify-center">
                <div className="flex items-center gap-2.5 mono text-xs text-muted">
                  <Spinner size={14} />
                  starting {liveAgent ?? agent ?? 'agent'}…
                </div>
              </div>
            )}
            {jumpNote && (
              <div
                key={jumpNote.id}
                onAnimationEnd={() => setJumpNote(null)}
                className="loom-jump-note absolute top-2 right-5 pointer-events-none text-[11px] mono px-2 py-0.5 rounded border border-accent-dim bg-surface text-accent shadow-lg"
              >
                {jumpNote.text}
              </div>
            )}
          </div>
          {resume && (statusOpen || artifactsOpen || notesOpen) && (
            <div className={`${statusOpen || artifactsOpen ? 'w-96' : 'w-80'} shrink-0 border-l border-edge flex flex-col min-h-0`}>
              {statusOpen && (
                <StatusPanel
                  chatId={resume}
                  state={brief}
                  onClose={() => setStatusOpen(false)}
                  className={artifactsOpen || notesOpen ? 'flex-[3]' : 'flex-1'}
                />
              )}
              {artifactsOpen && (
                <ArtifactsPanel
                  chatId={resume}
                  onClose={() => setArtifactsOpen(false)}
                  className={`${statusOpen || notesOpen ? 'flex-[3]' : 'flex-1'}${statusOpen ? ' border-t border-edge' : ''}`}
                />
              )}
              {notesOpen && (
                <NotesPanel
                  chatId={resume}
                  meta={{ title: title ?? liveAgent ?? resume.slice(0, 8), cwd, agent: liveAgent ?? agent ?? undefined }}
                  onClose={() => setNotesOpen(false)}
                  className={statusOpen || artifactsOpen ? 'flex-[2] border-t border-edge' : 'flex-1'}
                />
              )}
            </div>
          )}
        </div>

        {task && logsPanel.open && (
          <ServiceLogsPanel
            task={task}
            kind={logsPanel.kind}
            onKindChange={logsPanel.setKind}
            onClose={() => logsPanel.setOpen(false)}
          />
        )}

        {showText && resume && <CopyTextPanel chatId={resume} onClose={() => setShowText(false)} />}
        {showSearch && resume && <SearchPanel chatId={resume} onClose={() => setShowSearch(false)} />}
        <MentionPicker handleRef={mentionRef} sendRef={inputSendRef} chatId={resume} />
    </div>
  );
}
