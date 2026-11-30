import { useEffect, useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { useActiveProjectName } from '../chat/activeProject';
import { useOpenChat } from '../chat/openChat';
import { ArtifactRow } from './ArtifactRow';
import { bytes, kindOf, type Artifact } from './artifactsApi';
import { closeArtifactsModal, useArtifactsModalOpen } from './artifactsStore';

type Listing = { artifacts: Artifact[]; stats: { count: number; bytes: number }; counts: Record<string, number> };
const KINDS = ['html', 'claude-artifact', 'doc', 'slides', 'sheet', 'pdf', 'image', 'link'];

/** Every artifact your chats produced, across all projects (archived chats too): type to search titles and notes, filter by kind. Each row opens
 *  the thing or jumps to the chat that made it. The "I know an agent made a report for this, where is it?" finder. */
export function ArtifactsModal() {
  const open = useArtifactsModalOpen();
  const project = useActiveProjectName();
  const openChat = useOpenChat();
  const [q, setQ] = useState('');
  const [dq, setDq] = useState('');
  const [kind, setKind] = useState<string | null>(null);
  const [scope, setScope] = useState<'all' | 'project'>('all');

  useEffect(() => {
    const t = setTimeout(() => setDq(q.trim()), 200);
    return () => clearTimeout(t);
  }, [q]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && closeArtifactsModal();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  const proj = scope === 'project' ? project : null;
  const { data, isFetching } = useQuery({
    queryKey: ['artifacts', 'all', dq, kind, proj],
    queryFn: () => {
      const p = new URLSearchParams({ limit: '300' });
      if (dq) p.set('q', dq);
      if (kind) p.set('kind', kind);
      if (proj) p.set('project', proj);
      return fetch('/api/artifacts?' + p).then((r) => r.json() as Promise<Listing>);
    },
    enabled: open,
    placeholderData: keepPreviousData,
    refetchInterval: open ? 15_000 : false,
  });
  if (!open) return null;
  const items = data?.artifacts ?? [];
  const goChat = (a: Artifact) => {
    closeArtifactsModal();
    openChat({ resume: a.chat_id, cwd: a.cwd ?? undefined, title: a.chat_name ?? a.chat_id.slice(0, 8), mode: 'terminal', agent: a.agent ?? undefined });
  };
  const chip = (on: boolean) => `px-2 py-0.5 rounded border ${on ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'}`;

  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center bg-black/50 backdrop-blur-sm p-4 sm:p-10" onClick={closeArtifactsModal}>
      <div className="w-full max-w-3xl max-h-full flex flex-col rounded-xl border border-edge bg-surface shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="px-4 py-3 flex items-center gap-2.5 border-b border-edge shrink-0">
          <span className="text-sm font-semibold">Artifacts</span>
          <span className="text-[11px] mono text-muted">what your agents produced — reports, decks, docs, preview links</span>
          <div className="flex-1" />
          <button onClick={closeArtifactsModal} className="text-muted hover:text-ink text-lg leading-none px-1" aria-label="close">
            ✕
          </button>
        </div>
        <div className="px-4 py-3 border-b border-edge shrink-0 flex flex-col gap-2">
          <input
            autoFocus
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="search titles and notes — e.g. “churn report”, “booking funnel”, “deck”"
            className="w-full text-[13px] px-3 py-2 rounded bg-canvas border border-edge outline-none focus:border-accent"
          />
          <div className="flex items-center gap-1.5 flex-wrap text-[10px] mono">
            <button onClick={() => setKind(null)} className={chip(kind === null)}>
              all
            </button>
            {KINDS.map((k) => (
              <button key={k} onClick={() => setKind(kind === k ? null : k)} className={chip(kind === k)}>
                {kindOf(k).label}
              </button>
            ))}
            <div className="flex-1" />
            <button onClick={() => setScope('all')} className={chip(scope === 'all')}>
              all projects
            </button>
            {project && (
              <button onClick={() => setScope('project')} className={chip(scope === 'project')}>
                {project}
              </button>
            )}
          </div>
        </div>
        <div className="overflow-auto thin-scroll min-h-[6rem]">
          {items.map((a) => (
            <ArtifactRow key={a.id} a={a} showChat onGoChat={goChat} />
          ))}
          {!items.length && (
            <div className="text-center text-muted py-10 px-6 text-[12px] leading-relaxed">
              {isFetching ? (
                'searching…'
              ) : dq || kind ? (
                'No artifact matches that.'
              ) : (
                <>
                  Nothing logged yet.
                  <br />
                  Published Artifacts, report-like HTML files and decks/PDFs are picked up from your chats’ transcripts in the background; agents also log them with{' '}
                  <span className="mono">loom artifact add</span>.
                </>
              )}
            </div>
          )}
        </div>
        <div className="px-4 py-1.5 border-t border-edge shrink-0 text-[10px] mono text-muted/70">
          {data ? `${data.stats.count} artifacts across ${Object.keys(data.counts).length} chats · ${bytes(data.stats.bytes)} of copies kept in ~/.loom/artifacts` : ''}
          {items.length >= 300 ? ' · showing the newest 300' : ''}
        </div>
      </div>
    </div>
  );
}
