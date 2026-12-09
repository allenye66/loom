import { useEffect, useState } from 'react';
import { useTaskActions, type SetupStatus, type Task } from '../api';
import { Spinner } from '../components/Spinner';

/** The worktree's `setup:` (core/setuprun.py) in the chat header: "installing deps…" while it runs — the chat is already usable, and the agent
 *  has been told — and, if it failed / timed out / was interrupted by a loom restart, what happened, a way to read the log, and a re-run. */
export const setupBusy = (t?: Task | null) => t?.setup?.status === 'running';
export const setupBad = (t?: Task | null) => !!t?.setup && ['failed', 'timeout', 'interrupted'].includes(t.setup.status);

const fmt = (s: number) => (s < 90 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`);
const step = (s: SetupStatus) => (s.total > 1 ? `step ${s.step}/${s.total}` : '');
const dismissedKey = (t: Task) => `${t.id}@${Math.round(t.setup?.started_at ?? 0)}`;
const dismissed = new Set<string>(); // a failure you've read and don't care about stays hidden for that run (until a re-run)

export function SetupStrip({ task, onOpenLog }: { task: Task; onOpenLog: () => void }) {
  const a = useTaskActions();
  const s = task.setup;
  const running = s?.status === 'running';
  const [now, setNow] = useState(() => Date.now() / 1000);
  const [, bump] = useState(0);
  useEffect(() => {
    if (!running) return;
    const id = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(id);
  }, [running]);
  if (!s || s.status === 'done') return null;
  if (!running && dismissed.has(dismissedKey(task))) return null;

  if (running) {
    const el = Math.max(0, now - s.started_at);
    return (
      <div className="flex items-center gap-2 px-3 py-1 text-[11px] border-b border-edge bg-accent/5 text-muted" data-testid="setup-strip">
        <Spinner size={10} />
        <span className="text-accent mono">installing deps…</span>
        <span className="mono truncate min-w-0">
          {step(s)} {s.command ? `· ${s.command}` : ''} · {fmt(el)}
        </span>
        <span className="hidden sm:inline text-muted/70">— you can keep working; the agent has been told</span>
        <button onClick={onOpenLog} className="ml-auto shrink-0 px-2 py-0.5 rounded border border-edge hover:text-ink">
          log
        </button>
      </div>
    );
  }
  const what = s.status === 'timeout' ? 'setup timed out' : s.status === 'interrupted' ? 'setup was interrupted' : 'setup failed';
  return (
    <div className="flex items-center gap-2 px-3 py-1 text-[11px] border-b border-warn/40 bg-warn/10" data-testid="setup-strip">
      <span className="text-warn mono shrink-0">{what}</span>
      <span className="text-muted truncate min-w-0" title={s.message ?? ''}>
        {s.message ?? ''}
      </span>
      <span className="ml-auto flex items-center gap-1.5 shrink-0">
        <button onClick={onOpenLog} className="px-2 py-0.5 rounded border border-edge text-muted hover:text-ink">
          log
        </button>
        <button
          onClick={() => a.rerunSetup.mutate(task.id)}
          disabled={a.rerunSetup.isPending}
          title="run the repo's setup: commands again"
          className="px-2 py-0.5 rounded border border-warn/50 text-warn hover:bg-warn/20 disabled:opacity-50"
        >
          {a.rerunSetup.isPending ? 're-running…' : 're-run'}
        </button>
        <button
          onClick={() => {
            dismissed.add(dismissedKey(task));
            bump((n) => n + 1);
          }}
          title="hide this (it comes back if setup is re-run and fails again)"
          className="text-muted hover:text-ink leading-none px-1"
        >
          ✕
        </button>
      </span>
    </div>
  );
}
