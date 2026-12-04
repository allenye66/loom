import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from '../ui/toast';
import { useMenuAlign } from './useMenuAlign';

type Pr = {
  number: number;
  title: string;
  branch: string;
  url?: string | null;
  draft: boolean;
  author?: string | null;
  cross_repo: boolean;
  updated?: number | null;
  worktree: string | null; // a local worktree already on this branch
  current: boolean; // …and it's the one this chat is in
};
type Listing = { repo: string; slug: string | null; mine: boolean; here: { branch: string | null; path: string }; prs: Pr[]; note?: string };

const short = (p: string) => p.replace(/^\/Users\/[^/]+/, '~');

/** `⧉ terminal`: open a plain native shell — on THIS worktree (as before), or on the branch of any open PR of this repo. A PR whose branch already
 *  has a local worktree (a loom task's, or any other) opens a Terminal there; one that doesn't gets a new worktree next to loom's others
 *  (the branch is fetched first; nothing in any existing worktree is touched). core/prbranches.py, D37. */
export function ShellMenu({ cwd }: { cwd?: string }) {
  const [open, setOpen] = useState(false);
  const [scope, setScope] = useState<'mine' | 'all'>('mine');
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState<string | null>(null); // 'here' | 'pr<N>' while something is opening
  const box = useRef<HTMLDivElement>(null);
  const qc = useQueryClient();
  const align = useMenuAlign(open, box, 480);

  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', away);
    window.addEventListener('keydown', esc);
    return () => {
      document.removeEventListener('mousedown', away);
      window.removeEventListener('keydown', esc);
    };
  }, [open]);

  const { data, isFetching, error } = useQuery({
    queryKey: ['pr-branches', cwd, scope],
    queryFn: async () => {
      const r = await fetch(`/api/pr-branches?cwd=${encodeURIComponent(cwd!)}&scope=${scope}`);
      if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `HTTP ${r.status}`);
      return (await r.json()) as Listing;
    },
    enabled: open && !!cwd,
    // Worktree state changes under us (this menu creates them; so do loom and you): always re-ask when the picker opens. It's cheap — the
    // server caches GitHub's PR list for ~45 s and recomputes the worktree mapping from `git worktree list` every time.
    staleTime: 0,
    refetchOnWindowFocus: false,
    retry: false,
  });
  if (!cwd) return null;

  const openHere = async () => {
    setBusy('here');
    try {
      const r = await fetch('/api/shell', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ cwd }) });
      if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `HTTP ${r.status}`);
      setOpen(false);
    } catch (e) {
      toast(e instanceof Error ? e.message : 'couldn’t open a terminal', { kind: 'err' });
    }
    setBusy(null);
  };

  const openPr = async (pr: Pr) => {
    if (pr.current) return openHere(); // already this worktree
    setBusy(`pr${pr.number}`);
    const id = 'shell-open';
    toast(pr.worktree ? `opening ${pr.branch}…` : `creating a worktree for ${pr.branch}…`, { id, kind: 'pending' });
    try {
      const r = await fetch('/api/pr-branches/open', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ cwd, number: pr.number, branch: pr.branch, cross_repo: pr.cross_repo }),
      });
      const j = await r.json().catch(() => null);
      if (!r.ok) throw new Error(j?.detail ?? `HTTP ${r.status}`);
      toast(`${j.created ? 'new worktree' : 'worktree'} for ${j.branch} → ${short(j.path)}${j.behind ? ` · local branch is ${j.behind} behind origin — git pull` : ''}`, { id, kind: j.behind ? 'info' : 'ok', ttl: j.behind ? 7000 : undefined });
      void qc.invalidateQueries({ queryKey: ['pr-branches'] });
      setOpen(false);
    } catch (e) {
      toast(e instanceof Error ? e.message : 'couldn’t open that branch', { id, kind: 'err' });
    }
    setBusy(null);
  };

  const q = filter.trim().toLowerCase();
  const prs = (data?.prs ?? []).filter((p) => !q || `#${p.number} ${p.title} ${p.branch} ${p.author ?? ''}`.toLowerCase().includes(q));
  const chip = (on: boolean) => `px-1.5 py-0.5 rounded border ${on ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'}`;

  return (
    <div ref={box} className="relative shrink-0">
      <button
        onClick={() => setOpen((v) => !v)}
        title="open a plain shell (native Terminal) in this worktree — or on the branch of any open PR"
        className={`text-[11px] mono border rounded px-2 py-0.5 ${open ? 'border-accent-dim text-accent bg-accent/10' : 'text-muted hover:text-ink border-edge'}`}
      >
        ⧉<span className="@max-4xl:hidden"> terminal</span>
      </button>
      {open && (
        <div className={`absolute ${align === 'right' ? 'right-0' : 'left-0'} top-full mt-1.5 w-[30rem] max-w-[92vw] max-h-[72vh] z-50 rounded-lg border border-edge bg-surface shadow-2xl flex flex-col overflow-hidden`}>
          <button
            onClick={openHere}
            disabled={!!busy}
            className="px-3 py-2.5 text-left border-b border-edge hover:bg-surface-2 disabled:opacity-60 flex items-center gap-2 shrink-0"
          >
            <span className="text-[12px] text-ink">this worktree</span>
            <span className="text-[11px] mono text-accent truncate">{data?.here.branch ?? short(cwd)}</span>
            <div className="flex-1" />
            <span className="text-[10px] mono text-muted">{busy === 'here' ? 'opening…' : 'open'}</span>
          </button>
          <div className="px-3 py-2 border-b border-edge flex items-center gap-2 shrink-0 text-[10px] mono">
            <input
              autoFocus
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="open PRs — filter by title, branch, #, author…"
              className="flex-1 min-w-0 text-[11px] px-2 py-1 rounded bg-canvas border border-edge outline-none focus:border-accent"
            />
            <button onClick={() => setScope('mine')} className={chip(scope === 'mine')} title="open PRs you authored">
              mine
            </button>
            <button onClick={() => setScope('all')} className={chip(scope === 'all')} title="every open PR of this repo">
              everyone
            </button>
          </div>
          <div className="overflow-auto thin-scroll min-h-[3rem]">
            {isFetching && !data && <div className="px-4 py-5 text-[11px] text-muted text-center">asking GitHub for open PRs…</div>}
            {error && <div className="px-4 py-4 text-[11px] text-bad">{error instanceof Error ? error.message : String(error)}</div>}
            {data?.note && <div className="px-4 py-4 text-[11px] text-warn">{data.note}</div>}
            {data && !data.note && prs.length === 0 && (
              <div className="px-4 py-5 text-[11px] text-muted text-center">
                {q ? 'no open PR matches that' : scope === 'mine' ? 'you have no open PRs in this repo' : 'no open PRs in this repo'}
              </div>
            )}
            {prs.map((p) => (
              <button
                key={p.number}
                onClick={() => openPr(p)}
                disabled={!!busy}
                title={p.worktree ? `opens a Terminal in ${p.worktree}` : `fetches ${p.branch} and creates a worktree for it, then opens a Terminal there`}
                className="w-full text-left px-3 py-2 border-b border-edge last:border-b-0 hover:bg-surface-2 disabled:opacity-60 flex items-start gap-2"
              >
                <span className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted shrink-0 mt-0.5">#{p.number}</span>
                <span className="min-w-0 flex-1">
                  <span className="block text-[12px] text-ink truncate">{p.title}</span>
                  <span className="block text-[10px] mono text-muted truncate">
                    {p.cross_repo ? `pr-${p.number} (from a fork)` : p.branch}
                    {p.draft ? ' · draft' : ''}
                    {scope === 'all' && p.author ? ` · ${p.author}` : ''}
                  </span>
                </span>
                <span className={`text-[10px] mono shrink-0 mt-1 ${p.current ? 'text-accent' : p.worktree ? 'text-ok' : 'text-muted'}`}>
                  {busy === `pr${p.number}` ? 'opening…' : p.current ? '● here' : p.worktree ? '● worktree' : '+ new worktree'}
                </span>
              </button>
            ))}
          </div>
          {data?.slug && !data.note && (
            <div className="px-3 py-1.5 border-t border-edge text-[10px] mono text-muted/70 shrink-0">
              {data.slug} · “+ new worktree” fetches the branch and adds one next to your others
            </div>
          )}
        </div>
      )}
    </div>
  );
}
