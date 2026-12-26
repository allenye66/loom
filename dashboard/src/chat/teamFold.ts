import { useSyncExternalStore } from 'react';
import { COLLAPSED_TEAMS_KEY } from './teamModel';

// Which leaders' direct reports are folded away (D48). One store shared by the sidebar row's eye button and the open chat's header strip, so the two always
// agree; persisted (localStorage, keyed by the leader's chat id) and synced across tabs.

let state: Set<string> | null = null;
const listeners = new Set<() => void>();

const read = (): Set<string> => {
  try {
    const v = JSON.parse(localStorage.getItem(COLLAPSED_TEAMS_KEY) || '[]');
    return new Set(Array.isArray(v) ? v : []);
  } catch {
    return new Set();
  }
};
const snapshot = (): Set<string> => (state ??= read());
const commit = (next: Set<string>) => {
  state = next;
  try {
    localStorage.setItem(COLLAPSED_TEAMS_KEY, JSON.stringify([...next]));
  } catch {
    /* private mode / quota — it just won't persist */
  }
  listeners.forEach((f) => f());
};

export const isTeamFolded = (id: string): boolean => snapshot().has(id);

/** Fold or unfold one leader's direct reports. */
export function setTeamFold(id: string, folded: boolean): void {
  const cur = snapshot();
  if (cur.has(id) === folded) return;
  const next = new Set(cur);
  if (folded) next.add(id);
  else next.delete(id);
  commit(next);
}

export const toggleTeamFold = (id: string): void => setTeamFold(id, !isTeamFolded(id));

/** Show just this leader's team: unfold it and fold every other leader in `allLeaders` (what clicking one leader's button does while the global
 *  "hide workers" switch is on — reveal one team without bringing back all of them). */
export function revealOnly(id: string, allLeaders: Iterable<string>): void {
  const next = new Set(snapshot());
  for (const l of allLeaders) next.add(l);
  next.delete(id);
  commit(next);
}

const subscribe = (f: () => void) => {
  listeners.add(f);
  return () => {
    listeners.delete(f);
  };
};

if (typeof window !== 'undefined') {
  window.addEventListener('storage', (e) => {
    if (e.key === COLLAPSED_TEAMS_KEY) {
      state = read();
      listeners.forEach((f) => f());
    }
  });
}

/** The set of folded leader ids, live. */
export const useTeamFold = (): Set<string> => useSyncExternalStore(subscribe, snapshot);

/** Test hook: forget the cached state so the next read comes from storage again. */
export const _resetTeamFold = (): void => {
  state = null;
  listeners.clear();
};
