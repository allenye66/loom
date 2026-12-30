// Memory management (D49) — types for /api/memory and the plain-English meaning of each audit flag.

export type MemFlag = 'orphan' | 'old' | 'dead-refs' | 'big' | 'new' | 'changed';

export type MemFile = {
  path: string;
  file: string;
  title: string;
  description: string | null;
  type: string;
  size: number;
  tokens: number;
  mtime: number;
  age_days: number;
  sha: string;
  indexed: boolean;
  cited: number;
  dead_refs: number;
  flags: MemFlag[];
  kept: boolean;
  needs_review: boolean;
};

export type Instr = { path: string; name: string; bytes: number; tokens: number; sha: string; editable: boolean };

export type Counts = {
  files: number;
  indexed: number;
  needs_review: number;
  kept: number;
  bytes: number;
  dangling: number;
} & Record<MemFlag, number>;

export type AlwaysOn = { index_bytes: number; index_lines: number; instruction_bytes: number; global_bytes: number; tokens: number };

export type Scope = {
  id: string;
  name: string;
  kind: 'global' | 'project' | 'stray';
  root: string | null;
  memory_dir: string | null;
  note: string | null;
  counts: Counts;
  always_on: AlwaysOn;
};

export type Inventory = Scope & {
  files: MemFile[];
  instructions: Instr[];
  index: { path: string; exists: boolean; bytes: number; lines: number; tokens: number; sha: string | null; dangling: { file: string; line: number; raw: string }[] } | null;
};

export type FileBody = { path: string; kind: 'memory' | 'index' | 'instructions'; editable: boolean; content: string; sha: string; size: number; mtime: number; tokens: number };

export type ActionResult = { path?: string; ok: boolean; error?: string; trash_id?: string };

/** What each flag means for the agents — shown on hover and in the audit view. */
export const FLAG: Record<MemFlag, { label: string; tone: string; why: (f: MemFile) => string }> = {
  orphan: { label: 'not indexed', tone: 'text-warn border-warn/40', why: () => 'Not listed in MEMORY.md — agents only learn a memory exists from that index, so this one is never recalled.' },
  old: { label: 'old', tone: 'text-muted border-edge', why: (f) => `Untouched for ${Math.round(f.age_days)} days — may no longer be true.` },
  'dead-refs': { label: 'dead refs', tone: 'text-bad border-bad/40', why: (f) => `Cites ${f.cited} repo paths and ${f.dead_refs} of them no longer exist — the memory is probably describing code that is gone.` },
  big: { label: 'big', tone: 'text-muted border-edge', why: (f) => `~${fmtTokens(f.tokens)} tokens: a document more than a memory — an agent that opens it pays that every time.` },
  new: { label: 'new', tone: 'text-accent border-accent/40', why: () => 'Written since you first opened this panel — an agent saved it and nobody has reviewed it.' },
  changed: { label: 'changed', tone: 'text-accent border-accent/40', why: () => 'You kept this one, but an agent has edited it since — review the new version.' },
};

export const fmtTokens = (n: number) => (n >= 10_000 ? `${Math.round(n / 1000)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n}`);
export const fmtAge = (d: number) => (d < 1 ? 'today' : d < 60 ? `${Math.round(d)}d` : d < 700 ? `${Math.round(d / 30)}mo` : `${(d / 365).toFixed(1)}y`);

export async function memGet<T>(url: string): Promise<T> {
  const r = await fetch(url);
  if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `${r.status}`);
  return r.json();
}

export async function memAction(action: string, paths: string[], trash_id?: string): Promise<ActionResult[]> {
  const r = await fetch('/api/memory/action', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, paths, trash_id }) });
  if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `${r.status}`);
  return (await r.json()).results as ActionResult[];
}

export async function memWrite(path: string, content: string, expect_sha: string): Promise<{ sha: string }> {
  const r = await fetch('/api/memory/file', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path, content, expect_sha }) });
  if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `${r.status}`);
  return r.json();
}
