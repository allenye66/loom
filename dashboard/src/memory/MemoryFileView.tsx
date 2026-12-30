import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from '../ui/toast';
import { FLAG, fmtAge, fmtTokens, memGet, memWrite, type FileBody, type MemFile } from './memoryApi';
import { useMemoryActions, type MemAction } from './useMemoryActions';

/** One memory (or instructions) file: why it was flagged, its content, and what you can do with it — keep, edit, archive, delete, add to the index.
 *  Shared by the panel's file view and the audit stepper (which passes `onActed` to advance and `editRef` to bind the `e` key). */
export function MemoryFileView({
  path,
  info,
  onActed,
  onEditing,
  editSignal,
}: {
  path: string;
  info?: MemFile;
  onActed?: (action: MemAction) => void;
  onEditing?: (editing: boolean) => void;
  /** bump it to open the editor (the audit's `e` key) */
  editSignal?: number;
}) {
  const qc = useQueryClient();
  const { run } = useMemoryActions();
  const { data, error, isFetching, refetch } = useQuery({ queryKey: ['memory', 'file', path], queryFn: () => memGet<FileBody>('/api/memory/file?path=' + encodeURIComponent(path)), refetchOnWindowFocus: false, staleTime: 10_000, retry: false });
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [baseSha, setBaseSha] = useState('');  // the hash of the content the draft started from — the ONLY hash a save may quote (a refetch must never change it)
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setEditing(false);
  }, [path]);
  useEffect(() => onEditing?.(editing), [editing]);
  useEffect(() => {
    if (editSignal && data?.editable) startEdit(data);
  }, [editSignal]);

  const startEdit = (d: FileBody) => {
    setDraft(d.content);
    setBaseSha(d.sha);
    setEditing(true);
  };
  const act = async (a: MemAction) => {
    const r = await run(a, [path]);
    if (r.some((x) => x.ok)) onActed?.(a);
  };
  const save = async () => {
    if (!data || !baseSha) return;
    setBusy(true);
    try {
      await memWrite(path, draft, baseSha);
      toast('saved', { kind: 'ok' });
      setEditing(false);
      await qc.invalidateQueries({ queryKey: ['memory'] });
    } catch (e) {
      toast(e instanceof Error ? e.message : String(e), { kind: 'err', ttl: 9000 });
    } finally {
      setBusy(false);
    }
  };
  const btn = 'px-2.5 py-1 rounded border text-[11px] shrink-0 disabled:opacity-50';
  const flags = (info?.flags ?? []).filter(() => !info?.kept);

  if (error) {
    const gone = /can't read|gone/.test((error as Error).message);
    return <div className={`p-4 text-xs ${gone ? 'text-muted' : 'text-bad'}`}>{gone ? 'This file is gone (archived, deleted, or removed by an agent).' : (error as Error).message}</div>;
  }
  if (!data) return <div className="p-4 text-xs text-muted">{isFetching ? 'loading…' : ''}</div>;
  const isMem = data.kind === 'memory';
  return (
    <div className="flex flex-col min-h-0 flex-1">
      <div className="px-4 py-2 border-b border-edge shrink-0 space-y-1.5">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-sm font-semibold truncate max-w-[22rem]" title={path}>{info?.title ?? path.split('/').pop()}</span>
          {info && <span className="text-[10px] mono px-1.5 py-px rounded border border-edge text-muted">{info.type}</span>}
          <span className="text-[10px] mono text-muted">~{fmtTokens(data.tokens)} tokens · {info ? `${fmtAge(info.age_days)} old` : ''}</span>
          {info?.kept && <span className="text-[10px] mono text-ok">✓ kept</span>}
        </div>
        {flags.map((f) => (
          <div key={f} className="text-[11px] text-muted flex gap-2">
            <span className={`mono text-[9px] px-1 rounded border shrink-0 h-fit mt-0.5 ${FLAG[f].tone}`}>{FLAG[f].label}</span>
            <span>{info ? FLAG[f].why(info) : ''}</span>
          </div>
        ))}
        {data.kind === 'instructions' && (
          <div className="text-[11px] text-muted">Read-only here: this file is checked into the repo (or is your global config) — change it in your editor and review it in git. It is loaded into every chat of the project.</div>
        )}
        {data.kind === 'index' && <div className="text-[11px] text-muted">The index: this file is loaded into every chat of the project. Each line should point at one memory file.</div>}
        <div className="flex items-center gap-1.5 flex-wrap pt-0.5">
          {isMem && !editing && (
            <>
              <button disabled={!info} onClick={() => void act(info?.kept ? 'unkeep' : 'keep')} className={`${btn} ${info?.kept ? 'border-ok/50 text-ok' : 'border-edge text-ink hover:border-ok/60'}`} title="mark as reviewed: it stays as it is. If an agent edits it later it comes back for review">
                {info?.kept ? '✓ kept — undo' : 'keep'}
              </button>
              {info && !info.indexed && (
                <button onClick={() => void act('index')} className={`${btn} border-edge text-ink hover:border-accent/60`} title="add a line for it to MEMORY.md so agents learn it exists (it will be loaded-by-pointer in every chat of this project)">
                  add to index
                </button>
              )}
              <button onClick={() => void act('archive')} className={`${btn} border-edge text-ink hover:border-warn/60`} title="move it out of Claude's memory (and out of the index) into loom's archive — restorable">archive</button>
              <button onClick={() => void act('delete')} className={`${btn} border-edge text-bad hover:border-bad/60`} title="move it to loom's trash — restorable, never rm">delete</button>
            </>
          )}
          {data.editable && !editing && <button onClick={() => startEdit(data)} className={`${btn} border-edge text-ink hover:border-accent/60`}>edit</button>}
          {editing && (
            <>
              <button disabled={busy || draft === data.content} onClick={() => void save()} className={`${btn} border-accent text-accent`}>{busy ? 'saving…' : 'save'}</button>
              <button onClick={() => setEditing(false)} className={`${btn} border-edge text-muted`}>cancel</button>
              <button
                onClick={async () => {
                  const r = await refetch();
                  if (r.data) startEdit(r.data);
                  toast('loaded the latest version — your edit was replaced', { kind: 'info' });
                }}
                className={`${btn} border-edge text-muted`}
                title="discard your edit and start again from what is on disk now"
              >
                reload latest
              </button>
              <span className="text-[10px] text-muted">saving is refused if the file changed since you opened it</span>
            </>
          )}
          <button onClick={() => navigator.clipboard?.writeText(path).then(() => toast('path copied', { kind: 'ok' }))} className={`${btn} border-edge text-muted ml-auto`} title={path}>copy path</button>
        </div>
      </div>
      {editing ? (
        <textarea value={draft} onChange={(e) => setDraft(e.target.value)} spellCheck={false} className="flex-1 min-h-0 w-full resize-none p-4 text-[12px] mono leading-relaxed bg-surface-2/40 outline-none text-ink" />
      ) : (
        <pre className="flex-1 min-h-0 overflow-auto p-4 text-[12px] mono leading-relaxed whitespace-pre-wrap break-words text-ink/90">{data.content}</pre>
      )}
    </div>
  );
}
