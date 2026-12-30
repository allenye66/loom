import { useState } from 'react';
import { whenLabel } from '../term/searchModel';
import type { QaPin } from './qaPins';

const LONG = 520; // an answer longer than this (or with many lines) starts collapsed

const by = (p: QaPin): string =>
  p.answered_by === 'agent' ? 'answered by the agent' : p.answered_by === 'auto' ? 'auto: the agent’s last message — it logged no answer' : p.answered_by === 'user' ? 'edited by you' : '';

function PinCard({
  p,
  canJump,
  onJump,
  onEdit,
  onRemove,
}: {
  p: QaPin;
  canJump: boolean;
  onJump: (p: QaPin) => string | null | Promise<string | null>;
  onEdit: (id: number, patch: { question?: string; answer?: string }) => void;
  onRemove: (id: number) => void;
}) {
  const [full, setFull] = useState(false);
  const [editing, setEditing] = useState(false);
  const [q, setQ] = useState(p.question);
  const [a, setA] = useState(p.answer ?? '');
  const [copied, setCopied] = useState(false);
  const [fail, setFail] = useState<string | null>(null);
  const answer = p.answer ?? '';
  const long = answer.length > LONG || answer.split('\n').length > 9;
  const btn = 'text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink disabled:opacity-40 disabled:pointer-events-none shrink-0';
  const when = whenLabel(new Date(p.asked_at * 1000).toISOString());
  return (
    <div data-testid={`qa-pin-${p.n}`} className="rounded-md border border-edge bg-surface/60 px-3 py-2 mb-2">
      <div className="flex items-center gap-2 mb-1">
        <span className="text-[10px] mono text-muted/70">#{p.n}</span>
        {when && <span className="text-[10px] mono text-muted/60">{when}</span>}
        <div className="flex-1" />
        {!editing && (
          <>
            <button
              className={btn}
              onClick={async () => setFail(await onJump(p))}
              disabled={!canJump}
              title={canJump ? 'scroll the terminal to where you asked this' : 'this terminal can’t be scrolled to a message'}
            >
              jump ↗
            </button>
            {p.answer && (
              <button
                className={btn}
                onClick={() => {
                  navigator.clipboard?.writeText(`Q: ${p.question}\n\nA: ${answer}`);
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1200);
                }}
              >
                {copied ? 'copied' : 'copy'}
              </button>
            )}
            <button
              className={btn}
              onClick={() => {
                setQ(p.question);
                setA(p.answer ?? '');
                setEditing(true);
              }}
            >
              edit
            </button>
            <button className={`${btn} hover:text-bad`} onClick={() => onRemove(p.id)} title="remove this from the Q&A list (the conversation itself is untouched)">
              ✕
            </button>
          </>
        )}
      </div>
      {editing ? (
        <div className="space-y-1.5">
          <textarea value={q} onChange={(e) => setQ(e.target.value)} rows={2} className="w-full mono text-[12px] px-2 py-1 rounded bg-canvas border border-edge outline-none focus:border-accent" />
          <textarea
            value={a}
            onChange={(e) => setA(e.target.value)}
            rows={8}
            placeholder="the answer (leave empty to wait for the agent to log one)"
            className="w-full mono text-[12px] px-2 py-1 rounded bg-canvas border border-edge outline-none focus:border-accent"
          />
          <div className="flex gap-1.5 justify-end">
            <button className={btn} onClick={() => setEditing(false)}>
              cancel
            </button>
            <button
              className={`${btn} text-accent border-accent-dim`}
              onClick={() => {
                onEdit(p.id, { question: q, answer: a });
                setEditing(false);
              }}
            >
              save
            </button>
          </div>
        </div>
      ) : (
        <>
          <div className="flex gap-2 text-[12.5px] leading-relaxed">
            <span className="text-[10px] mono text-accent pt-0.5">Q</span>
            <div className="whitespace-pre-wrap break-words text-ink font-medium min-w-0">{p.question}</div>
          </div>
          <div className="flex gap-2 text-[12.5px] leading-relaxed mt-1.5">
            <span className="text-[10px] mono text-ok pt-0.5">A</span>
            {p.answer === null ? (
              <div className="text-muted mono text-[11px] pt-0.5">waiting for the agent to log its answer…</div>
            ) : (
              <div className="min-w-0 flex-1">
                <div className={`whitespace-pre-wrap break-words text-ink/90 ${long && !full ? 'line-clamp-6' : ''}`}>{answer}</div>
                {long && (
                  <button onClick={() => setFull(!full)} className="text-[11px] mono text-accent mt-0.5">
                    {full ? 'show less' : 'show the full answer'}
                  </button>
                )}
                <div className="text-[10px] mono text-muted/60 mt-1">{by(p)}</div>
              </div>
            )}
          </div>
        </>
      )}
      {fail && <div className="mt-1 text-[11px] text-warn">Couldn’t jump: {fail}</div>}
    </div>
  );
}

/** The chat's Q&A (D52): only the questions you marked, each with the answer its agent logged. A side panel — like notes — so it can stay open next to the terminal. */
export function QaPanel({
  pins,
  canJump,
  onJump,
  onEdit,
  onRemove,
  onClose,
  className = '',
}: {
  pins: QaPin[];
  canJump: boolean;
  onJump: (p: QaPin) => string | null | Promise<string | null>;
  onEdit: (id: number, patch: { question?: string; answer?: string }) => void;
  onRemove: (id: number) => void;
  onClose: () => void;
  className?: string;
}) {
  const shown = [...pins].reverse();
  return (
    <div data-testid="qa-panel" className={`min-h-0 bg-surface flex flex-col ${className}`}>
      <div className="px-3 py-2 flex items-center gap-2 border-b border-edge shrink-0">
        <span className="text-[11px] mono text-accent shrink-0">★ Q&amp;A</span>
        <span className="text-[10px] mono text-muted truncate flex-1">{pins.length ? `${pins.length} kept` : 'nothing kept yet'}</span>
        <button onClick={onClose} className="text-[11px] mono text-muted hover:text-ink px-1" title="close">
          ✕
        </button>
      </div>
      <div className="flex-1 overflow-auto thin-scroll px-3 py-2">
        {shown.length === 0 ? (
          <div className="text-muted mono text-[11px] leading-relaxed py-2">
            Only questions you mark are kept here, so it stays short.
            <br />
            <br />
            Type <span className="text-ink">$</span> at the start of a message — it turns into <span className="text-ink">★</span> (like <span className="text-ink">#</span> opens a chat picker) — and send it. The
            agent answers as usual and logs a short standalone answer, which lands here. (Writing <span className="text-ink">★</span> or <span className="text-ink">q:</span> yourself works too; <span className="text-ink">$$</span> types a
            literal $.)
          </div>
        ) : (
          shown.map((p) => <PinCard key={p.id} p={p} canJump={canJump} onJump={onJump} onEdit={onEdit} onRemove={onRemove} />)
        )}
      </div>
    </div>
  );
}
