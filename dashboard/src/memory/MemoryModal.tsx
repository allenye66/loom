import { useEffect, useMemo, useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { useActiveProjectName } from '../chat/activeProject';
import { MemoryAudit } from './MemoryAudit';
import { MemoryFileView } from './MemoryFileView';
import { FLAG, fmtAge, fmtTokens, memGet, type Inventory, type MemFile, type MemFlag, type Scope } from './memoryApi';
import { closeMemoryModal, useMemoryModal } from './memoryStore';
import { useMemoryActions } from './useMemoryActions';

type Filter = 'review' | 'all' | 'kept' | MemFlag;
type Sort = 'suspicious' | 'oldest' | 'biggest' | 'newest' | 'name';
type View = { kind: 'list' } | { kind: 'file'; path: string } | { kind: 'audit'; paths: string[] };

const FILTERS: [Filter, string][] = [['review', 'needs review'], ['all', 'all'], ['orphan', 'not indexed'], ['dead-refs', 'dead refs'], ['old', 'old'], ['big', 'big'], ['new', 'new'], ['changed', 'changed'], ['kept', 'kept']];
const score = (f: MemFile) => (f.flags.includes('dead-refs') ? 3 : 0) + (f.flags.includes('orphan') ? 2 : 0) + (f.flags.includes('old') ? 1 : 0) + (f.flags.includes('big') ? 1 : 0);
const matches = (f: MemFile, flt: Filter) => (flt === 'all' ? true : flt === 'review' ? f.needs_review : flt === 'kept' ? f.kept : f.flags.includes(flt) && !f.kept);
const sorters: Record<Sort, (a: MemFile, b: MemFile) => number> = {
  suspicious: (a, b) => score(b) - score(a) || b.age_days - a.age_days,
  oldest: (a, b) => b.age_days - a.age_days,
  biggest: (a, b) => b.size - a.size,
  newest: (a, b) => a.age_days - b.age_days,
  name: (a, b) => a.title.localeCompare(b.title),
};

/** What Claude remembers about each project, and a way to audit it: the files agents saved, which of them are actually loaded (the index), which are stale or
 *  orphaned, and keep / edit / archive / delete — with undo. Memory belongs to Claude; loom only reads it, edits it on request, and moves files to a trash it can restore. */
export function MemoryModal() {
  const { open, scope: wanted } = useMemoryModal();
  const project = useActiveProjectName();
  const { run } = useMemoryActions();
  const [scopeId, setScopeId] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>('review');
  const [sort, setSort] = useState<Sort>('suspicious');
  const [view, setView] = useState<View>({ kind: 'list' });
  const [sel, setSel] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && (view.kind === 'list' ? closeMemoryModal() : setView({ kind: 'list' }));
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, view.kind]);

  const overview = useQuery({ queryKey: ['memory', 'overview'], queryFn: () => memGet<{ scopes: Scope[] }>('/api/memory').then((d) => d.scopes), enabled: open, refetchInterval: open ? 30_000 : false });
  const scopes = overview.data ?? [];
  useEffect(() => {
    if (!open || !scopes.length) return;
    if (scopeId && scopes.some((s) => s.id === scopeId)) return;
    const prefer = wanted ?? (project ? `project:${project}` : null);
    setScopeId((scopes.find((s) => s.id === prefer) ?? scopes.find((s) => s.counts.files > 0) ?? scopes[0]).id);
  }, [open, scopes.length, wanted, project]);
  useEffect(() => {
    setSel(new Set());
    setView({ kind: 'list' });
    setFilter('review');
  }, [scopeId]);

  const inv = useQuery({
    queryKey: ['memory', 'scope', scopeId],
    queryFn: () => memGet<Inventory>('/api/memory/scope?id=' + encodeURIComponent(scopeId!)),
    enabled: open && !!scopeId,
    placeholderData: keepPreviousData,
  });
  const data = inv.data && inv.data.id === scopeId ? inv.data : undefined;
  const files = useMemo(() => (data ? data.files.filter((f) => matches(f, filter)).sort(sorters[sort]) : []), [data, filter, sort]);
  if (!open) return null;

  const byPath = new Map((data?.files ?? []).map((f) => [f.path, f]));
  const allSel = files.length > 0 && files.every((f) => sel.has(f.path));
  const toggle = (p: string) => setSel((s) => { const n = new Set(s); if (n.has(p)) n.delete(p); else n.add(p); return n; });
  const bulk = async (a: 'keep' | 'archive' | 'delete' | 'index') => {
    await run(a, [...sel]);
    setSel(new Set());
  };
  const chip = (on: boolean) => `px-2 py-0.5 rounded border text-[11px] ${on ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-ink'}`;
  const c = data?.counts;
  const ao = data?.always_on;
  const idxTok = ao ? Math.round(ao.index_bytes / 4) : 0;
  const insTok = ao ? Math.round(ao.instruction_bytes / 4) : 0;
  const globTok = ao ? Math.round(ao.global_bytes / 4) : 0;
  const groups: [string, Scope[]][] = [['', scopes.filter((s) => s.kind === 'global')], ['Projects', scopes.filter((s) => s.kind === 'project')], ['Other memory folders', scopes.filter((s) => s.kind === 'stray')]];

  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center bg-black/50 backdrop-blur-sm p-4 sm:p-8" onClick={closeMemoryModal} data-testid="memory-modal">
      <div className="w-full max-w-6xl h-[88vh] flex flex-col rounded-xl border border-edge bg-surface shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="px-4 py-3 flex items-center gap-2.5 border-b border-edge shrink-0">
          <span className="text-sm font-semibold">Memory</span>
          <span className="text-[11px] text-muted hidden sm:inline">what Claude remembers about each project — and what actually gets loaded</span>
          <button onClick={closeMemoryModal} className="ml-auto text-muted hover:text-ink text-sm leading-none" title="close (esc)">✕</button>
        </div>
        <div className="flex flex-1 min-h-0">
          <div className="w-60 shrink-0 border-r border-edge overflow-y-auto py-2" data-testid="memory-scopes">
            {groups.map(([label, list]) => list.length > 0 && (
              <div key={label || 'g'} className="mb-2">
                {label && <div className="px-3 py-1 text-[10px] uppercase tracking-wide text-muted/70">{label}</div>}
                {list.map((s) => (
                  <button key={s.id} onClick={() => setScopeId(s.id)} title={s.note ?? s.root ?? ''} data-testid={`memory-scope-${s.id}`}
                    className={`w-full text-left px-3 py-1.5 flex items-center gap-2 text-xs border-l-2 ${s.id === scopeId ? 'bg-surface-2 border-accent text-ink' : 'border-transparent text-muted hover:bg-surface-2/60 hover:text-ink'}`}>
                    <span className="truncate flex-1">{s.name}</span>
                    {s.counts.files > 0 && <span className="mono text-[10px] text-muted">{s.counts.files}</span>}
                    {s.counts.needs_review > 0 && <span className="mono text-[10px] px-1 rounded bg-warn/15 text-warn" title={`${s.counts.needs_review} need review`}>{s.counts.needs_review}</span>}
                  </button>
                ))}
              </div>
            ))}
            {!scopes.length && <div className="px-3 text-xs text-muted">{overview.isFetching ? 'loading…' : 'no memory found'}</div>}
          </div>
          <div className="flex-1 min-w-0 flex flex-col min-h-0">
            {!data ? (
              <div className="p-6 text-xs text-muted">{inv.isFetching ? 'reading memory…' : ''}</div>
            ) : view.kind === 'audit' ? (
              <MemoryAudit paths={view.paths} infoOf={(p) => byPath.get(p)} onExit={() => setView({ kind: 'list' })} />
            ) : view.kind === 'file' ? (
              <div className="flex flex-col min-h-0 flex-1">
                <div className="px-4 py-1.5 border-b border-edge shrink-0"><button onClick={() => setView({ kind: 'list' })} className="text-[11px] text-muted hover:text-ink">← back to {data.name}</button></div>
                <MemoryFileView key={view.path} path={view.path} info={byPath.get(view.path)} onActed={(a) => (a === 'archive' || a === 'delete') && setView({ kind: 'list' })} />
              </div>
            ) : (
              <>
                <div className="px-4 py-3 border-b border-edge shrink-0 space-y-1.5" data-testid="memory-summary">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-sm font-semibold">{data.name}</span>
                    {data.note && <span className="text-[11px] text-warn">{data.note}</span>}
                  </div>
                  {ao && (data.kind !== 'stray' || data.files.length === 0) && (
                    <div className="text-[11px] text-muted" title="Loaded into every chat in this project: the memory index, this project's CLAUDE.md + rules, and your global CLAUDE.md. Topic files are only read when an agent opens one.">
                      <span className="text-ink">Loaded into every chat here: ~{fmtTokens(ao.tokens)} tokens</span>
                      {data.kind === 'project' && <> — memory index {ao.index_lines} lines (~{fmtTokens(idxTok)}) · project instructions (~{fmtTokens(insTok)}) · your global CLAUDE.md (~{fmtTokens(globTok)})</>}
                      {data.kind === 'global' && <> — your ~/.claude CLAUDE.md and rules; every chat in every project starts with these</>}
                    </div>
                  )}
                  {data.kind === 'stray' && <div className="text-[11px] text-muted">These files are never loaded by the project's other chats.</div>}
                  {c && data.files.length > 0 && (
                    <div className="text-[11px] text-muted">
                      {c.files} memory files (~{fmtTokens(Math.round(c.bytes / 4))} tokens in all) · <span className="text-ink">{c.indexed} in the index</span>, so agents can find them · <span className={c.orphan ? 'text-warn' : ''}>{c.orphan} not indexed (agents never see them)</span>
                      {c.dangling > 0 && <span className="text-bad"> · {c.dangling === 1 ? '1 index line points' : `${c.dangling} index lines point`} at a file that no longer exists</span>}
                    </div>
                  )}
                </div>
                {data.files.length > 0 && (
                  <div className="px-4 py-2 border-b border-edge shrink-0 flex items-center gap-1.5 flex-wrap">
                    {FILTERS.map(([k, label]) => {
                      const n = k === 'all' ? c!.files : k === 'review' ? c!.needs_review : k === 'kept' ? c!.kept : c![k];
                      if (k !== 'all' && k !== 'review' && !n) return null;
                      return <button key={k} onClick={() => { setFilter(k); setSel(new Set()); }} className={chip(filter === k)} data-testid={`memory-filter-${k}`}>{label} <span className="mono opacity-70">{n}</span></button>;
                    })}
                    <select value={sort} onChange={(e) => setSort(e.target.value as Sort)} className="ml-auto text-[11px] mono bg-surface border border-edge rounded px-1.5 py-0.5 text-muted">
                      {(['suspicious', 'oldest', 'biggest', 'newest', 'name'] as Sort[]).map((s) => <option key={s} value={s}>sort: {s}</option>)}
                    </select>
                    <button disabled={!c!.needs_review} onClick={() => setView({ kind: 'audit', paths: data.files.filter((f) => f.needs_review).sort(sorters.suspicious).map((f) => f.path) })} data-testid="memory-audit-start"
                      className="px-2.5 py-0.5 rounded border border-accent text-accent text-[11px] disabled:opacity-40" title="step through everything that needs review, one at a time">
                      audit {c!.needs_review} →
                    </button>
                  </div>
                )}
                {sel.size > 0 && (
                  <div className="px-4 py-1.5 border-b border-edge shrink-0 flex items-center gap-1.5 bg-accent/5 text-[11px]" data-testid="memory-bulkbar">
                    <span className="text-accent">{sel.size} selected</span>
                    <button onClick={() => void bulk('keep')} className={chip(false)}>keep</button>
                    <button onClick={() => void bulk('index')} className={chip(false)} title="add each to MEMORY.md (loaded by pointer in every chat)">add to index</button>
                    <button onClick={() => void bulk('archive')} className={chip(false)} title="out of Claude's memory into loom's archive — undo from the toast or the trash">archive</button>
                    <button onClick={() => void bulk('delete')} className={`${chip(false)} text-bad`} title="to loom's trash — restorable">delete</button>
                    <button onClick={() => setSel(new Set())} className="ml-auto text-muted hover:text-ink">clear</button>
                  </div>
                )}
                <div className="flex-1 min-h-0 overflow-y-auto">
                  {data.files.length > 0 && (
                    <div className="px-4 py-1 flex items-center gap-2 text-[10px] text-muted border-b border-edge/60 sticky top-0 bg-surface z-[1]">
                      <input type="checkbox" checked={allSel} onChange={() => setSel(allSel ? new Set() : new Set(files.map((f) => f.path)))} title="select everything in this list" />
                      <span>{files.length} shown</span>
                    </div>
                  )}
                  {files.map((f) => (
                    <div key={f.path} data-testid={`memory-row-${f.file}`} className={`group px-4 py-1.5 flex items-center gap-2 border-b border-edge/40 hover:bg-surface-2/50 ${sel.has(f.path) ? 'bg-accent/5' : ''}`}>
                      <input type="checkbox" checked={sel.has(f.path)} onChange={() => toggle(f.path)} />
                      <button onClick={() => setView({ kind: 'file', path: f.path })} className="min-w-0 flex-1 text-left">
                        <div className="text-xs truncate">{f.title}{f.kept && <span className="text-ok text-[10px] ml-1.5">✓ kept</span>}</div>
                        {f.description && <div className="text-[10px] text-muted truncate">{f.description}</div>}
                      </button>
                      <div className="flex items-center gap-1 shrink-0">
                        {(f.kept ? [] : f.flags).map((fl) => <span key={fl} title={FLAG[fl].why(f)} className={`mono text-[9px] px-1 rounded border ${FLAG[fl].tone}`}>{FLAG[fl].label}</span>)}
                      </div>
                      <span className="mono text-[10px] text-muted w-8 text-right shrink-0">{f.type.slice(0, 4)}</span>
                      <span className="mono text-[10px] text-muted w-9 text-right shrink-0" title={`${Math.round(f.age_days)} days since modified`}>{fmtAge(f.age_days)}</span>
                      <span className="mono text-[10px] text-muted w-10 text-right shrink-0" title="approx. tokens an agent pays to read it">{fmtTokens(f.tokens)}</span>
                    </div>
                  ))}
                  {data.files.length > 0 && files.length === 0 && <div className="p-6 text-xs text-muted">{filter === 'review' ? 'Nothing needs review. ✓' : 'Nothing matches this filter.'}</div>}
                  {data.files.length === 0 && data.kind !== 'global' && <div className="p-6 text-xs text-muted">No memory saved for this {data.kind === 'project' ? 'project' : 'folder'} yet.</div>}
                  {(data.index || data.instructions.length > 0) && (
                    <div className="px-4 py-3 mt-2 space-y-1" data-testid="memory-always-on">
                      <div className="text-[10px] uppercase tracking-wide text-muted/70">Always loaded</div>
                      {data.index?.exists && (
                        <button onClick={() => setView({ kind: 'file', path: data.index!.path })} className="w-full flex items-center gap-2 text-left text-xs hover:bg-surface-2/50 px-1 py-1 rounded">
                          <span className="truncate flex-1">MEMORY.md <span className="text-muted">— the index ({data.index.lines} lines)</span></span>
                          <span className="mono text-[10px] text-muted">~{fmtTokens(data.index.tokens)}</span>
                        </button>
                      )}
                      {data.instructions.map((i) => (
                        <button key={i.path} onClick={() => setView({ kind: 'file', path: i.path })} className="w-full flex items-center gap-2 text-left text-xs hover:bg-surface-2/50 px-1 py-1 rounded">
                          <span className="truncate flex-1">{i.name} <span className="text-muted">— read-only here</span></span>
                          <span className="mono text-[10px] text-muted">~{fmtTokens(i.tokens)}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
