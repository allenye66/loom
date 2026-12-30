import { useEffect, useRef, useState } from 'react';
import { MemoryFileView } from './MemoryFileView';
import type { MemFile } from './memoryApi';
import { useMemoryActions, type MemAction } from './useMemoryActions';

/** Walk the flagged memories one at a time: read it, then keep / archive / delete / add to the index / edit — with the keyboard if you like.
 *  The queue is a snapshot of what needed review when you started (acting on one doesn't reshuffle the rest). Everything is undoable from the toast. */
export function MemoryAudit({ paths, infoOf, onExit }: { paths: string[]; infoOf: (path: string) => MemFile | undefined; onExit: () => void }) {
  const { run } = useMemoryActions();
  const [i, setI] = useState(0);
  const [done, setDone] = useState<Record<string, MemAction>>({});
  const [editing, setEditing] = useState(false);
  const [editSignal, setEditSignal] = useState(0);
  const path = paths[i];
  const info = path ? infoOf(path) : undefined;
  const iRef = useRef(i);
  iRef.current = i;

  const next = () => setI((n) => Math.min(paths.length, n + 1));
  const act = async (a: MemAction) => {
    if (!path) return;
    const r = await run(a, [path]);
    if (r.some((x) => x.ok)) {
      setDone((d) => ({ ...d, [path]: a }));
      next();
    }
  };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (editing || e.metaKey || e.ctrlKey || e.altKey || (t && ['TEXTAREA', 'INPUT'].includes(t.tagName))) return;
      const k = e.key.toLowerCase();
      if (k === 'k') void act(info?.kept ? 'unkeep' : 'keep');
      else if (k === 'a') void act('archive');
      else if (k === 'd') void act('delete');
      else if (k === 'i' && info && !info.indexed) void act('index');
      else if (k === 'e') setEditSignal((n) => n + 1);
      else if (k === ' ' || k === 'arrowright') (e.preventDefault(), next());
      else if (k === 'arrowleft') setI((n) => Math.max(0, n - 1));
      else return;
      e.stopPropagation();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  });

  const counts = Object.values(done).reduce<Record<string, number>>((m, a) => ((m[a] = (m[a] ?? 0) + 1), m), {});
  const summary = (
    <span className="text-[11px] text-muted mono min-w-0 truncate">
      {counts.keep ? `kept ${counts.keep}` : ''} {counts.archive ? `· archived ${counts.archive}` : ''} {counts.delete ? `· deleted ${counts.delete}` : ''} {counts.index ? `· indexed ${counts.index}` : ''}
    </span>
  );
  if (!path)
    return (
      <div className="flex-1 flex flex-col items-center justify-center gap-3 text-sm">
        <div className="text-ok">Audit finished — {Object.keys(done).length} of {paths.length} decided</div>
        {summary}
        <button onClick={onExit} className="px-3 py-1 rounded border border-edge hover:border-accent/60 text-xs">back to the list</button>
      </div>
    );
  return (
    <div className="flex flex-col min-h-0 flex-1" data-testid="memory-audit">
      <div className="px-4 py-2 border-b border-edge flex items-center gap-3 shrink-0 text-xs">
        <span className="font-semibold">Audit</span>
        <span className="mono text-muted whitespace-nowrap shrink-0">{i + 1} / {paths.length}</span>
        <div className="flex-1 h-1 rounded bg-surface-2 overflow-hidden max-w-[8rem] min-w-[3rem]"><div className="h-full bg-accent" style={{ width: `${(i / paths.length) * 100}%` }} /></div>
        {summary}
        <span className="text-muted ml-auto hidden xl:inline whitespace-nowrap">keys: <b>k</b>eep · <b>a</b>rchive · <b>d</b>elete · <b>i</b>ndex · <b>e</b>dit · space skip · ← back</span>
        <div className="ml-auto xl:ml-0 flex items-center gap-1.5 shrink-0">
          <button onClick={() => setI((n) => Math.max(0, n - 1))} disabled={i === 0} className="px-2 py-0.5 rounded border border-edge text-muted hover:text-ink disabled:opacity-40 whitespace-nowrap">←</button>
          <button onClick={next} className="px-2 py-0.5 rounded border border-edge text-muted hover:text-ink whitespace-nowrap">skip →</button>
          <button onClick={onExit} className="px-2 py-0.5 rounded border border-edge text-muted hover:text-ink whitespace-nowrap">exit</button>
        </div>
      </div>
      <MemoryFileView key={path} path={path} info={info} onActed={(a) => { setDone((d) => ({ ...d, [path]: a })); next(); }} onEditing={setEditing} editSignal={editSignal} />
    </div>
  );
}
