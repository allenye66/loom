import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import type { Recovery } from '../api';
import { Spinner } from '../components/Spinner';
import { toast } from '../ui/toast';

/** Claude's turn died on an API error (or its process did) — what loom is doing about it (core/recovery.py, D45): retrying with backoff, waiting to see whether a
 *  retry worked, gave up, or won't retry (a usage limit / expired login …). Shown in the chat header; the sidebar row carries a chip, the bell an alert. */
export const recoveryKey = (chatId: string) => ['recovery', chatId] as const;

export const fmtIn = (s: number) => (s < 90 ? `${Math.max(1, Math.round(s))}s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);

/** The short text for a sidebar chip. */
export function recoveryChip(r: Recovery): { text: string; tone: 'warn' | 'bad' | 'accent' } {
  if (r.status === 'retrying') return { text: `API error · retry ${r.next_in != null ? 'in ' + fmtIn(r.next_in) : 'soon'}`, tone: 'warn' };
  if (r.status === 'nudged') return { text: 'API error · retried…', tone: 'accent' };
  if (r.status === 'gave_up') return { text: 'API error · gave up', tone: 'bad' };
  return { text: r.label, tone: 'bad' };
}

export function RecoveryStrip({ chatId }: { chatId: string }) {
  const qc = useQueryClient();
  const { data, dataUpdatedAt } = useQuery({
    queryKey: recoveryKey(chatId),
    queryFn: () => fetch(`/api/chats/${chatId}/recovery`).then((r) => r.json()).then((d) => (d.recovery ?? null) as Recovery | null),
    refetchInterval: 3000,
  });
  const [, tick] = useState(0); // only to re-render once a second while a countdown shows
  const [busy, setBusy] = useState(false);
  const [hidden, setHidden] = useState<string | null>(null);
  const rec = data ?? null;
  const counting = rec?.status === 'retrying' && rec.next_in != null;
  useEffect(() => {
    if (!counting) return;
    const id = window.setInterval(() => tick((n) => n + 1), 1000);
    return () => window.clearInterval(id);
  }, [counting]);
  if (!rec) return null;
  const hideKey = `${rec.since}:${rec.status}`;
  if (hidden === hideKey) return null;
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: recoveryKey(chatId) });
    void qc.invalidateQueries({ queryKey: ['recovery'] });
    void qc.invalidateQueries({ queryKey: ['inbox'] });
  };
  const act = async (path: 'retry' | 'stop') => {
    setBusy(true);
    const r = await fetch(`/api/chats/${chatId}/recovery/${path}`, { method: 'POST' }).catch(() => null);
    setBusy(false);
    if (r && !r.ok) toast((await r.json().catch(() => null))?.detail ?? `couldn’t ${path}`, { kind: 'err' });
    refresh();
  };
  // `next_in` is as of the last poll: count down from THEN (a clock read now — not one kept in state, which may be older than the data)
  const left = rec.next_in != null ? Math.max(0, rec.next_in - Math.max(0, Date.now() - dataUpdatedAt) / 1000) : null;
  const btn = 'px-2 py-0.5 rounded border shrink-0 disabled:opacity-50';
  const live = rec.status === 'retrying' || rec.status === 'nudged';
  const crash = rec.kind === 'crash';
  const what = crash ? 'The agent process exited' : `API error · ${rec.label}`;
  return (
    <div className={`flex items-center gap-2 px-3 py-1 text-[11px] border-b ${live ? 'border-edge bg-accent/5' : 'border-warn/40 bg-warn/10'}`} data-testid="recovery-strip">
      {live && <Spinner size={10} />}
      <span className={`mono shrink-0 ${live ? 'text-accent' : 'text-warn'}`}>{what}</span>
      <span className="text-muted truncate min-w-0" title={rec.text}>
        {rec.status === 'retrying' && `— ${left != null && left < 1 ? 'retrying now…' : `retrying${left != null ? ` in ${fmtIn(left)}` : ''}`} · attempt ${rec.attempts + 1}/${rec.max}`}
        {rec.status === 'nudged' && `— sent “continue” (attempt ${rec.attempts}/${rec.max}), waiting to see if it worked`}
        {rec.status === 'gave_up' && `— gave up after ${rec.attempts} automatic ${crash ? 'restart' : 'retr'}${rec.attempts === 1 ? (crash ? '' : 'y') : crash ? 's' : 'ies'}`}
        {rec.status === 'blocked' && `${rec.reset ? ` — resets ${rec.reset}` : ''} — ${rec.advice || 'loom won’t retry this one'}`}
      </span>
      <span className="ml-auto flex items-center gap-1.5 shrink-0">
        {rec.can_retry && (
          <button onClick={() => act('retry')} disabled={busy} title="send the agent “continue” right now" className={`${btn} border-accent-dim text-accent hover:bg-accent/10`}>
            retry now
          </button>
        )}
        {live ? (
          <button onClick={() => act('stop')} disabled={busy} title="stop retrying this error" className={`${btn} border-edge text-muted hover:text-ink`}>
            stop
          </button>
        ) : (
          <button onClick={() => setHidden(hideKey)} title="hide this" className="text-muted hover:text-ink leading-none px-1">
            ✕
          </button>
        )}
      </span>
    </div>
  );
}
