import { useEffect, useState } from 'react';
import { Spinner } from '../components/Spinner';
import type { PendingChat } from './openChat';

/** The content pane while a new task's worktree is being made (`POST /tasks`: git worktree add, then up to ~10 s for the repo's
 *  `setup:` — a slower one carries on in the background, shown as "installing deps…"; `setup_blocking: true` waits for all of it).
 *  Once it returns, the chat opens and the terminal pane shows its own "starting <agent>…" until the agent prints. */
export function CreatingPane({ pending }: { pending: PendingChat }) {
  const [secs, setSecs] = useState(0);
  useEffect(() => {
    const t0 = Date.now();
    const id = window.setInterval(() => setSecs(Math.floor((Date.now() - t0) / 1000)), 1000);
    return () => window.clearInterval(id);
  }, [pending.id]);
  return (
    <div className="flex-1 min-w-0 flex flex-col items-center justify-center gap-3 p-10 text-center">
      <Spinner size={22} />
      <div className="mono text-sm text-ink">creating {pending.branch}…</div>
      <div className="text-xs text-muted max-w-sm">
        making the git worktree (and giving the repo’s setup a few seconds) — then {pending.agent} starts here.
        {secs >= 3 && <span className="mono"> {secs}s</span>}
        {secs >= 20 && (
          <span className="block mt-2 text-muted/80">
            Taking longer than usual: this repo may set <span className="mono">setup_blocking: true</span> (wait for the whole install), or the server is busy.
          </span>
        )}
      </div>
    </div>
  );
}
