// Teams (D48): which chats nest under which lead in the sidebar, what a lead's chip says, and what hiding workers hides. Pure — no React, no fetches —
// so the nesting rules (loops, absent leads, order) can be tested without a browser.

export type TeamRow = {
  id: string;
  reportsTo?: string | null;
  lead?: boolean;
  lastReport?: { at: number; status?: string | null; text: string } | null;
  lastActive?: number; // epoch seconds of the chat's newest transcript write
};

export type ReportState = 'done' | 'blocked' | 'progress' | null;
/** The chat's last `loom report` stays true only until the chat moves on: a worker that reported "done" and was then given more to do is not done. (A report is
 *  followed by a few seconds of the agent's closing message, hence the grace.) */
export const REPORT_STALE_S = 90;
export function reportState(r: Pick<TeamRow, 'lastReport' | 'lastActive'>): ReportState {
  const rep = r.lastReport;
  if (!rep?.status) return null;
  if (r.lastActive && rep.at && r.lastActive > rep.at + REPORT_STALE_S) return null;
  if (rep.status === 'question') return 'blocked'; // a question is a block: the worker can't go on until it's answered
  return rep.status as ReportState;
}

/** A chat's liveness, as the sidebar already decides it (terminal activity + the hook's "waiting" marker). */
export type Liveness = 'working' | 'needs' | 'idle' | 'stopped';

export type Teams = {
  /** lead id → the workers that report to it and are in the list, in list order */
  workers: Map<string, string[]>;
  /** ids drawn under their lead (their lead is in the list and the chain above them is a tree) — not at the top level */
  nested: Set<string>;
  /** ids with workers in the list, or marked as leads */
  leads: Set<string>;
};

const MAX_HOPS = 12;

/** Group `rows` (already in display order) into teams. A worker nests only when its lead is in the SAME list (an archived or other-project lead leaves
 *  it a plain row — never hidden by a lead you can't see), and never through a loop (corrupt data must not make rows vanish). */
export function buildTeams(rows: TeamRow[]): Teams {
  const byId = new Map(rows.map((r) => [r.id, r]));
  const workers = new Map<string, string[]>();
  const nested = new Set<string>();
  const leads = new Set<string>();
  for (const r of rows) {
    if (r.lead) leads.add(r.id);
    const lead = r.reportsTo;
    if (!lead || lead === r.id || !byId.has(lead)) continue;
    // walk up: this row nests only if the chain reaches a row with no (present) lead without revisiting anyone
    const seen = new Set<string>([r.id]);
    let cur: string | null | undefined = lead;
    let ok = false;
    for (let hops = 0; cur && hops < MAX_HOPS; hops++) {
      if (seen.has(cur)) break;
      seen.add(cur);
      const next: string | null | undefined = byId.get(cur)?.reportsTo;
      if (!next || !byId.has(next)) {
        ok = true;
        break;
      }
      cur = next;
    }
    if (!ok) continue;
    nested.add(r.id);
    leads.add(lead);
    (workers.get(lead) ?? workers.set(lead, []).get(lead)!).push(r.id);
  }
  return { workers, nested, leads };
}

export type FlatRow<T> = { row: T; depth: number };

/** The rows as drawn, top to bottom: each top-level row, then (unless the team is collapsed or workers are hidden) its workers, recursively.
 *  `ordered` is the display order of ALL rows (nested ones too); branches start at `starts` (default: every non-nested row — a category group passes its own). */
export function flattenTeams<T extends TeamRow>(
  ordered: T[],
  teams: Teams,
  opts: { hideWorkers: boolean; collapsed: Set<string> },
  starts?: T[],
): FlatRow<T>[] {
  const byId = new Map(ordered.map((r) => [r.id, r]));
  const out: FlatRow<T>[] = [];
  const walk = (r: T, depth: number, path: Set<string>) => {
    out.push({ row: r, depth });
    if (opts.hideWorkers || opts.collapsed.has(r.id)) return;
    for (const wid of teams.workers.get(r.id) ?? []) {
      const w = byId.get(wid);
      if (w && !path.has(wid)) walk(w, depth + 1, new Set([...path, wid]));
    }
  };
  for (const r of starts ?? ordered.filter((x) => !teams.nested.has(x.id))) walk(r, 0, new Set([r.id]));
  return out;
}

/** Everyone below `leadId`, at any depth (a lead of leads rolls up its whole tree). */
export function descendants(leadId: string, teams: Teams): string[] {
  const out: string[] = [];
  const seen = new Set<string>([leadId]);
  const stack = [...(teams.workers.get(leadId) ?? [])];
  while (stack.length) {
    const id = stack.shift()!;
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(id);
    stack.push(...(teams.workers.get(id) ?? []));
  }
  return out;
}

export type Rollup = { total: number; working: number; needs: number; done: number; blocked: number; attention: number };

/** What a lead's chip says about its team: how many are working, waiting on the user, reported done / blocked. Each worker counts once, by the most specific thing
 *  known: working beats everything; a fresh report (blocked / done) beats "idle at the prompt" — a worker that finished its turn after reporting done is done, not
 *  waiting on the user. A worker never waits on the USER (its lead speaks for them), so `needs` here means "stopped without reporting" — the lead's to chase.
 *  `attention` is what is worth a glance even when the workers are hidden. */
export function rollup(leadId: string, teams: Teams, rows: Map<string, TeamRow>, liveness: (id: string) => Liveness): Rollup {
  const r: Rollup = { total: 0, working: 0, needs: 0, done: 0, blocked: 0, attention: 0 };
  for (const id of descendants(leadId, teams)) {
    r.total++;
    const l = liveness(id);
    const rs = rows.get(id) ? reportState(rows.get(id)!) : null;
    if (l === 'working') r.working++;
    else if (rs === 'blocked') r.blocked++;
    else if (rs === 'done') r.done++;
    else if (l === 'needs') r.needs++;
  }
  r.attention = r.needs + r.blocked;
  return r;
}

/** The chip text: "3 · 1 working · 1 needs you" — the count of workers first, then what they are doing (parts that are zero are left out). Short on purpose: the
 *  sidebar is narrow; the tooltip spells it out. */
export function rollupText(r: Rollup): string {
  const bits = [`${r.total}`];
  if (r.working) bits.push(`${r.working} working`);
  if (r.needs) bits.push(`${r.needs} waiting`); // stopped at its prompt without reporting — the lead's to look at, not the user's
  if (r.blocked) bits.push(`${r.blocked} blocked`);
  if (r.done) bits.push(r.done === r.total ? 'all done' : `${r.done} done`);
  return bits.join(' · ');
}

export const HIDE_WORKERS_KEY = 'loom.sidebar.hideWorkers';
export const COLLAPSED_TEAMS_KEY = 'loom.sidebar.collapsedTeams';
