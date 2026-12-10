import { useState } from 'react';
import { Highlighted } from './Highlighted';
import type { QaTurn } from './qaModel';
import { whenLabel } from './searchModel';

const LONG = 420; // an answer longer than this (or with many lines) starts collapsed
const SHOW = 30; // peer messages / other replies listed before "+N more"

/** One of your questions with its answer (D43). The answer is readable right here — jumping the terminal to it is the secondary action — and what surrounded it
 *  (the agent's other lines, messages from other agents, tool calls) is counted and one click away, not in the way. */
export function QaCard({
  t,
  query,
  vi,
  on,
  canJump,
  fail,
  onSelect,
  onJumpAnswer,
  onJumpQuestion,
}: {
  t: QaTurn;
  query: string;
  vi: number;
  on: boolean;
  canJump: boolean;
  fail?: string;
  onSelect: () => void;
  onJumpAnswer: () => void;
  onJumpQuestion: () => void;
}) {
  const [full, setFull] = useState(false);
  const [others, setOthers] = useState(false);
  const [peers, setPeers] = useState(false);
  const [copied, setCopied] = useState(false);
  const answer = t.answer;
  const rest = t.replies.filter((r) => r.idx !== answer?.idx);
  const long = !!answer && (answer.text.length > LONG || answer.text.split('\n').length > 6);
  const when = whenLabel(t.ts);
  const qText = String(t.q.text ?? '') || '[image]';
  const btn = 'text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink disabled:opacity-40 disabled:pointer-events-none shrink-0';
  const toggle = (open: boolean, set: (v: boolean) => void, label: string) => (
    <button onClick={() => set(!open)} className={`text-[10px] mono hover:text-ink ${open ? 'text-accent' : 'text-muted/80'}`}>
      {open ? '▾' : '▸'} {label}
    </button>
  );
  return (
    <div
      data-vi={vi}
      onClick={onSelect}
      className={`rounded-md border-l-2 mb-1.5 px-3 py-2 ${on ? 'bg-surface-2 border-accent' : 'border-transparent bg-surface/40 hover:bg-surface-2/60'}`}
    >
      <div className="flex items-center gap-2 mb-1">
        <span className="text-[10px] mono text-muted/70">#{t.n}</span>
        {when && <span className="text-[10px] mono text-muted/60">{when}</span>}
        {t.q.queued && <span className="text-[10px] mono text-muted/60" title="you sent this while the agent was busy">queued</span>}
        {t.live && !answer && <span className="text-[10px] mono text-accent animate-pulse">no reply yet…</span>}
        <div className="flex-1" />
        {answer && (
          <button
            className={btn}
            title="copy the answer"
            onClick={(e) => {
              e.stopPropagation();
              void navigator.clipboard?.writeText(answer.text).then(() => {
                setCopied(true);
                window.setTimeout(() => setCopied(false), 1200);
              });
            }}
          >
            {copied ? 'copied' : 'copy'}
          </button>
        )}
        <button className={btn} disabled={!canJump} title="scroll the terminal to your question" onClick={(e) => { e.stopPropagation(); onJumpQuestion(); }}>
          question ↗
        </button>
        <button className={btn} disabled={!canJump || !answer} title="scroll the terminal to the answer" onClick={(e) => { e.stopPropagation(); onJumpAnswer(); }}>
          answer ↗
        </button>
      </div>
      <div className="flex gap-2">
        <span className="text-[10px] mono uppercase text-accent shrink-0 pt-[3px] w-3">Q</span>
        <div className="whitespace-pre-wrap break-words text-ink/90 line-clamp-2 min-w-0">
          <Highlighted text={qText} q={query} />
        </div>
      </div>
      {answer ? (
        <div className="flex gap-2 mt-1.5">
          <span className="text-[10px] mono uppercase text-ok shrink-0 pt-[3px] w-3">A</span>
          <div className="min-w-0 flex-1">
            <div className={`whitespace-pre-wrap break-words text-ink select-text ${!full && long ? 'line-clamp-6' : ''}`}>
              <Highlighted text={answer.text} q={query} />
            </div>
            {long && (
              <button onClick={() => setFull(!full)} className="text-[10px] mono text-accent hover:underline mt-0.5">
                {full ? 'collapse' : 'show the full answer'}
              </button>
            )}
          </div>
        </div>
      ) : (
        !t.live && <div className="mt-1.5 pl-5 text-[11px] mono text-muted/70">the agent didn’t write a reply to this one</div>
      )}
      {(rest.length > 0 || t.peers.length > 0 || t.tools > 0) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-0.5 mt-1.5 pl-5">
          {rest.length > 0 && toggle(others, setOthers, `${rest.length} other line${rest.length === 1 ? '' : 's'} from the agent`)}
          {t.peers.length > 0 && toggle(peers, setPeers, `${t.peers.length} message${t.peers.length === 1 ? '' : 's'} from other agents`)}
          {t.tools > 0 && <span className="text-[10px] mono text-muted/60">{t.tools} tool call{t.tools === 1 ? '' : 's'}</span>}
        </div>
      )}
      {others && (
        <div className="mt-1 ml-5 pl-2 border-l border-edge text-[11.5px] text-muted space-y-1">
          {rest.slice(0, SHOW).map((r) => (
            <div key={r.idx} className="whitespace-pre-wrap break-words line-clamp-3">
              {r.text}
            </div>
          ))}
          {rest.length > SHOW && <div className="mono text-[10px]">+{rest.length - SHOW} more</div>}
        </div>
      )}
      {peers && (
        <div className="mt-1 ml-5 pl-2 border-l border-warn/40 text-[11.5px] text-muted space-y-1">
          {t.peers.slice(0, SHOW).map((p) => (
            <div key={p.idx} className="break-words">
              <span className="mono text-[10px] text-warn/80">{p.label}</span>
              {p.queued && <span className="mono text-[10px] text-muted/60"> · queued</span>}
              <div className="whitespace-pre-wrap line-clamp-2">{p.text}</div>
              {p.reply && <div className="whitespace-pre-wrap line-clamp-2 text-muted/70 pl-3">↳ {p.reply.text}</div>}
            </div>
          ))}
          {t.peers.length > SHOW && <div className="mono text-[10px]">+{t.peers.length - SHOW} more</div>}
        </div>
      )}
      {fail && <div className="mt-1 text-[11px] text-warn">Couldn’t jump: {fail}</div>}
    </div>
  );
}
