import { useEffect, useMemo, useRef, useState } from 'react';
import { Highlighted } from './Highlighted';
import { QaCard } from './QaList';
import type { QaTurn } from './qaModel';
import { whenLabel, type Result, type SearchMode } from './searchModel';

export interface SearchState {
  open: boolean; // the results list is showing
  q: string;
  mode: SearchMode;
  active: number | null; // index into the results of the message the terminal was last jumped to (the floating bar shows while set)
}
export type JumpOutcome = { ok: true; approx?: boolean } | { ok: false; reason: string };

const ROLE = (kind: string): [string, string] =>
  kind === 'user' ? ['you', 'text-accent'] : kind === 'error' ? ['error', 'text-bad'] : ['claude', 'text-muted'];
const CAP = 400; // rows rendered at once

/** Search a chat's transcript and jump the terminal to what you find. Two scopes: everything (your messages, claude's replies, thinking, tool calls/results)
 *  or just the messages you sent — all of them when the box is empty, so you can walk your whole side of the session. Newest first; ↑/↓ pick, Enter jumps. A
 *  click (or Enter) scrolls the terminal to that message, flashes it, and hands over to the floating bar (JumpBar) so you can keep stepping while you read. */
export function SearchPanel({
  state,
  setState,
  results,
  nPrompts,
  nItems,
  turns,
  nTurns,
  loading,
  canJump,
  onJump,
  onJumpQuestion,
  onClose,
}: {
  state: SearchState;
  setState: (f: (s: SearchState) => SearchState) => void;
  results: Result[]; // in Q&A mode: one per turn, pointing at its answer
  nPrompts: number;
  nItems: number;
  turns: QaTurn[]; // the Q&A turns matching the box (same order and length as `results` in Q&A mode)
  nTurns: number;
  loading: boolean;
  canJump: boolean;
  onJump: (resultIndex: number) => JumpOutcome;
  onJumpQuestion: (resultIndex: number) => JumpOutcome;
  onClose: () => void;
}) {
  const query = state.q.trim();
  const [sel, setSel] = useState(0); // position in the list as shown (newest first)
  const [fails, setFails] = useState<Record<number, string>>({});
  const listRef = useRef<HTMLDivElement>(null);
  const order = useMemo(() => results.map((_, i) => i).reverse(), [results]);
  const shown = order.slice(0, CAP);
  const totalMatches = results.reduce((n, r) => n + r.snip.count, 0);

  useEffect(() => {
    setSel(0);
    setFails({});
  }, [state.q, state.mode]);
  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>(`[data-vi="${sel}"]`)?.scrollIntoView({ block: 'nearest' });
  }, [sel]);

  const jump = (vi: number, toQuestion = false) => {
    const ri = shown[vi];
    if (ri === undefined) return;
    setSel(vi);
    const out = (toQuestion ? onJumpQuestion : onJump)(ri);
    if (!out.ok) setFails((f) => ({ ...f, [ri]: out.reason }));
  };
  const chip = (on: boolean) =>
    `text-[11px] mono px-2 py-1 rounded border shrink-0 ${on ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'}`;

  return (
    <div className="absolute inset-0 z-10 bg-canvas flex flex-col">
      <div className="flex flex-wrap items-center gap-2 px-4 py-2 border-b border-edge bg-surface shrink-0">
        <span className="text-[11px] mono text-accent shrink-0">🔍 search chat</span>
        <input
          autoFocus
          value={state.q}
          onChange={(e) => setState((s) => ({ ...s, q: e.target.value }))}
          onKeyDown={(e) => {
            if (e.key === 'Escape') onClose();
            else if (e.key === 'ArrowDown') {
              e.preventDefault();
              setSel((v) => Math.min(shown.length - 1, v + 1));
            } else if (e.key === 'ArrowUp') {
              e.preventDefault();
              setSel((v) => Math.max(0, v - 1));
            } else if (e.key === 'Enter' && shown.length) {
              e.preventDefault();
              jump(sel);
            }
          }}
          placeholder={state.mode === 'mine' ? 'filter your messages… (empty = all of them)' : state.mode === 'qa' ? 'filter questions and answers… (empty = all of them)' : 'keywords…'}
          className="flex-1 min-w-[10rem] mono text-sm px-2.5 py-1 rounded bg-canvas border border-edge outline-none focus:border-accent"
        />
        <button onClick={() => setState((s) => ({ ...s, mode: 'all' }))} className={chip(state.mode === 'all')} title="search everything in the conversation">
          everything
        </button>
        <button
          onClick={() => setState((s) => ({ ...s, mode: 'mine' }))}
          className={chip(state.mode === 'mine')}
          title="only the messages you sent — empty box lists all of them, newest first"
        >
          my messages{nPrompts ? ` · ${nPrompts}` : ''}
        </button>
        <button
          onClick={() => setState((s) => ({ ...s, mode: 'qa' }))}
          className={chip(state.mode === 'qa')}
          title="each question you asked with the agent’s answer — readable here, without scrolling the terminal. Newest first"
        >
          Q&amp;A{nTurns ? ` · ${nTurns}` : ''}
        </button>
        {loading && (
          <span className="inline-flex items-center gap-1.5 text-[11px] mono text-muted shrink-0">
            <span className="inline-block w-3 h-3 rounded-full border-2 border-edge border-t-accent animate-spin" />
            loading…
          </span>
        )}
        {!loading && (query || state.mode === 'mine' || state.mode === 'qa') && (
          <span className="text-[11px] mono text-muted shrink-0">
            {state.mode === 'mine'
              ? `${results.length} of ${nPrompts}`
              : state.mode === 'qa'
                ? `${turns.length} of ${nTurns}`
                : `${results.length} msg · ${totalMatches} match${totalMatches === 1 ? '' : 'es'}`}
          </span>
        )}
        <button onClick={onClose} className="text-xs px-2.5 py-1.5 rounded border border-edge text-muted hover:text-ink shrink-0">
          close
        </button>
      </div>
      <div ref={listRef} className="flex-1 overflow-auto thin-scroll px-3 py-2 text-[12.5px] leading-relaxed">
        {loading && (
          <div className="flex items-center justify-center gap-2 text-muted mono text-xs py-10">
            <span className="inline-block w-3.5 h-3.5 rounded-full border-2 border-edge border-t-accent animate-spin" />
            loading transcript…
          </div>
        )}
        {!loading && state.mode === 'all' && !query && (
          <div className="text-muted mono text-xs px-2 py-2 leading-relaxed">
            Type keywords to search this chat{nItems ? ` (${nItems} messages)` : ''} — your messages, claude’s replies, thinking, and tool calls/results. Click a result (or
            press ↑/↓ then Enter) to jump the terminal to it.
            <br />
            To walk through just what <em>you</em> sent, pick “my messages”.
          </div>
        )}
        {!loading && state.mode === 'mine' && nPrompts === 0 && <div className="text-muted mono text-xs px-2 py-2">You haven’t sent any messages in this chat yet.</div>}
        {!loading && state.mode === 'qa' && nTurns === 0 && <div className="text-muted mono text-xs px-2 py-2">You haven’t sent any messages in this chat yet.</div>}
        {!loading && ((state.mode === 'all' && query) || (state.mode === 'mine' && nPrompts > 0) || (state.mode === 'qa' && nTurns > 0)) && results.length === 0 && (
          <div className="text-muted mono text-xs px-2 py-2">no matches for “{query}”</div>
        )}
        {!canJump && results.length > 0 && (
          <div className="text-[11px] mono text-warn/80 px-2 pb-2">This terminal can’t be scrolled to a message (classic tmux session) — results are read-only.</div>
        )}
        {state.mode === 'qa' &&
          shown.map((ri, vi) => (
            <QaCard
              key={turns[ri].qIdx}
              t={turns[ri]}
              query={query}
              vi={vi}
              on={vi === sel}
              canJump={canJump}
              fail={fails[ri]}
              onSelect={() => setSel(vi)}
              onJumpAnswer={() => jump(vi)}
              onJumpQuestion={() => jump(vi, true)}
            />
          ))}
        {state.mode !== 'qa' && shown.map((ri, vi) => {
          const r = results[ri];
          const [label, color] = r.it.peer ? ['other agent', 'text-warn'] : ROLE(r.it.kind);
          const when = whenLabel(r.it.ts);
          const on = vi === sel;
          return (
            <button
              key={r.idx}
              data-vi={vi}
              onClick={() => jump(vi)}
              disabled={!canJump}
              title={canJump ? 'jump the terminal to this message' : undefined}
              className={`group w-full text-left px-3 py-2 rounded-md border-l-2 mb-0.5 ${on ? 'bg-surface-2 border-accent' : 'border-transparent hover:bg-surface-2/60'} ${canJump ? 'cursor-pointer' : 'cursor-default'}`}
            >
              <div className="flex items-center gap-2 mb-0.5">
                <span className={`text-[10px] mono uppercase tracking-wide ${color}`}>{label}</span>
                {r.n != null && <span className="text-[10px] mono text-muted/70">#{r.n}</span>}
                {when && <span className="text-[10px] mono text-muted/60">{when}</span>}
                {r.snip.count > 1 && <span className="text-[10px] mono text-muted/60">{r.snip.count} matches</span>}
                <div className="flex-1" />
                {canJump && <span className="text-[10px] mono text-accent opacity-0 group-hover:opacity-100">{on ? '↵ ' : ''}jump ↗</span>}
              </div>
              <div className="whitespace-pre-wrap break-words text-ink/90 line-clamp-4">
                <Highlighted text={r.snip.text} q={query} />
              </div>
              {fails[ri] && <div className="mt-1 text-[11px] text-warn">Couldn’t jump: {fails[ri]}</div>}
            </button>
          );
        })}
        {order.length > CAP && <div className="text-muted mono text-[11px] px-3 py-2">showing the newest {CAP} of {order.length} — narrow the search to see older ones</div>}
      </div>
    </div>
  );
}

/** Floats over the top-right of the terminal after a jump: step to the older / newer result without going back to the list. */
export function JumpBar({
  label,
  pos,
  total,
  note,
  onOlder,
  onNewer,
  onList,
  onClose,
}: {
  label: string;
  pos: number;
  total: number;
  note: string | null;
  onOlder: () => void;
  onNewer: () => void;
  onList: () => void;
  onClose: () => void;
}) {
  const btn = 'px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink hover:bg-surface-2 disabled:opacity-40 disabled:pointer-events-none';
  return (
    <div className="absolute top-2 right-5 z-10 flex items-center gap-1.5 rounded-lg border border-edge bg-surface/95 backdrop-blur px-2 py-1 shadow-xl text-[11px] mono max-w-[92%]">
      <button className={btn} onClick={onOlder} disabled={pos <= 0} title="the previous match, going back in the conversation">
        ‹ older
      </button>
      <span className="text-ink tabular-nums">
        {pos + 1} / {total}
      </span>
      <button className={btn} onClick={onNewer} disabled={pos >= total - 1} title="the next match, going forward in the conversation">
        newer ›
      </button>
      <span className="text-muted truncate max-w-[14rem]" title={label}>
        {label}
      </span>
      {note && <span className="text-warn truncate max-w-[16rem]">{note}</span>}
      <button className={btn} onClick={onList} title="back to the results list">
        list
      </button>
      <button className="px-1 text-muted hover:text-ink" onClick={onClose} title="close">
        ✕
      </button>
    </div>
  );
}
