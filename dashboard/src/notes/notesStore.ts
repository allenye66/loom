/**
 * Per-chat notes — stored in loom's SQLite (`chat_notes`), not the browser (D50).
 *
 * They used to live in localStorage, which hid them from agents (`loom notes`, `loom whoami`) and tied them to one browser. Now the server is the truth: this module keeps a
 * cache for the UI, saves edits (debounced) with the `updated` stamp the edit started from, and polls so an agent's changes show up. If a save is REFUSED because the note
 * moved on (an agent added a line while you were typing) the user's draft is kept and a conflict is exposed (`useNoteConflict`) — never a silent overwrite.
 *
 * Notes that an older version kept in this browser are imported once (adds only what the server lacks) and the old key is set aside.
 */
import { useSyncExternalStore } from 'react';
import type { AgentId } from '../api';

export type Note = {
  id: string; // chat id this note belongs to
  text: string;
  updated: number; // epoch ms of the last edit (the server's stamp — what a save must quote)
  updatedBy?: string; // 'user' | the chat id of the agent that wrote it
  title: string; // chat title (for the modal / reopen)
  cwd?: string;
  agent?: AgentId;
  repo?: string; // the project the chat belongs to
};

type NotesMap = Record<string, Note>;

const LEGACY_KEY = 'loom.chatNotes';
const LEGACY_DONE = 'loom.chatNotes.migrated';
const POLL_MS = 10_000;
const SAVE_DEBOUNCE_MS = 600;

let cache: NotesMap = {};
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((l) => l());

// Edits not yet confirmed by the server: the text to save and the `updated` it started from.
const dirty = new Map<string, { text: string; base: number; meta: NoteMeta; timer?: ReturnType<typeof setTimeout> }>();
// Saves the server refused: id → what is stored now.
let conflicts: Record<string, Note> = {};

type ServerNote = { id: string; text: string; updated: number; updated_by?: string; title?: string; cwd?: string | null; agent?: string | null; repo?: string | null };
const fromServer = (n: ServerNote): Note => ({
  id: n.id,
  text: n.text,
  updated: n.updated,
  updatedBy: n.updated_by,
  title: n.title || n.id.slice(0, 8),
  cwd: n.cwd ?? undefined,
  agent: n.agent === 'claude' || n.agent === 'grok' || n.agent === 'codex' ? n.agent : undefined,
  repo: n.repo ?? undefined,
});

async function importLegacy(): Promise<void> {
  try {
    if (localStorage.getItem(LEGACY_DONE)) return;
    const raw = JSON.parse(localStorage.getItem(LEGACY_KEY) || '{}');
    const items = Object.entries((raw && typeof raw === 'object' ? raw : {}) as Record<string, any>)
      .filter(([, n]) => n && typeof n.text === 'string' && n.text.trim())
      .map(([id, n]) => ({ id, text: n.text, updated: typeof n.updated === 'number' ? n.updated : 0 }));
    if (items.length) {
      const r = await fetch('/api/notes/import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ notes: items }) });
      if (!r.ok) return; // try again next time
    }
    localStorage.setItem(LEGACY_DONE, new Date().toISOString()); // the old key stays as a backup; nothing reads it any more
  } catch {
    /* offline / private mode: the import runs on a later load */
  }
}

/** Pull the server's notes into the cache. An edit still being typed (or refused) is kept as the user's draft — the server's version only replaces notes you haven't touched. */
async function sync(): Promise<void> {
  try {
    const r = await fetch('/api/notes');
    if (!r.ok) return;
    const list = ((await r.json()).notes ?? []) as ServerNote[];
    const next: NotesMap = {};
    for (const n of list) next[n.id] = fromServer(n);
    for (const [id, d] of dirty) {
      const theirs = next[id];
      if (theirs && theirs.updated > d.base && theirs.text !== d.text) conflicts = { ...conflicts, [id]: theirs }; // it moved on while you were typing
      next[id] = { ...(theirs ?? cache[id] ?? { id, title: d.meta.title || id.slice(0, 8) }), id, text: d.text, updated: d.base } as Note;
    }
    cache = next;
    emit();
  } catch {
    /* server unreachable — keep what we have */
  }
}

let timer: ReturnType<typeof setInterval> | undefined;
let started = false;
function start() {
  if (started) return;
  started = true;
  void importLegacy().then(sync);
  timer = setInterval(() => document.visibilityState !== 'hidden' && void sync(), POLL_MS);
  if (typeof window !== 'undefined') window.addEventListener('focus', () => void sync());
}
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  start();
  return () => {
    listeners.delete(fn);
    if (!listeners.size && timer) {
      clearInterval(timer);
      timer = undefined;
      started = false;
    }
  };
};

export type NoteMeta = { title?: string; cwd?: string; agent?: AgentId; repo?: string };

async function flush(id: string): Promise<void> {
  const d = dirty.get(id);
  if (!d) return;
  d.timer = undefined;
  try {
    const r = await fetch(`/api/chats/${id}/notes`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: d.text, base_updated: d.base }) });
    if (r.status === 409) {
      const cur = (await r.json())?.detail?.current;
      if (cur) conflicts = { ...conflicts, [id]: { ...(cache[id] ?? { id, title: d.meta.title || id.slice(0, 8) }), id, text: cur.text, updated: cur.updated, updatedBy: cur.updated_by } as Note };
      emit();
      return; // keep the draft; the user chooses
    }
    if (!r.ok) return; // keep the draft dirty; the next edit retries
    const n = (await r.json()).note as { text: string; updated: number; updated_by: string } | null;
    if (dirty.get(id) === d) dirty.delete(id);
    else if (n && dirty.get(id)) dirty.get(id)!.base = n.updated; // typed more while this save was in flight: the next one builds on this
    if (n && !dirty.has(id)) cache = { ...cache, [id]: { ...(cache[id] ?? { id, title: d.meta.title || id.slice(0, 8) }), id, text: n.text, updated: n.updated, updatedBy: n.updated_by } as Note };
    if (!n) {
      const c = { ...cache };
      delete c[id];
      cache = c;
    }
    emit();
  } catch {
    /* offline: the draft stays dirty and the next edit (or sync) retries */
  }
}

/** Write (or, on empty text, clear) the note for a chat. Saved to the server after a short pause; the text shows at once. */
export function setNote(id: string, text: string, meta: NoteMeta = {}) {
  const existing = cache[id];
  const prev = dirty.get(id);
  if (!text.trim() && !existing && !prev) return;
  if (prev?.timer) clearTimeout(prev.timer);
  const entry = { text, base: prev?.base ?? existing?.updated ?? 0, meta: { ...(prev?.meta ?? {}), ...meta }, timer: undefined as ReturnType<typeof setTimeout> | undefined };
  entry.timer = setTimeout(() => void flush(id), SAVE_DEBOUNCE_MS);
  dirty.set(id, entry);
  if (!text.trim()) {
    const c = { ...cache };
    delete c[id];
    cache = c;
  } else {
    cache = { ...cache, [id]: { id, text, updated: existing?.updated ?? 0, updatedBy: 'user', title: meta.title || existing?.title || id.slice(0, 8), cwd: meta.cwd ?? existing?.cwd, agent: meta.agent ?? existing?.agent, repo: meta.repo ?? existing?.repo } };
  }
  emit();
}

/** The server fills in each note's project, so there is nothing to backfill; kept so callers needn't change. */
export function setNoteRepos(_repos: Record<string, string>) {}

export function deleteNote(id: string) {
  if (!cache[id] && !dirty.has(id)) return;
  setNote(id, '');
}

/** The server's current version of a note whose save was refused (an agent or another tab edited it while you were typing), if any. */
export function useNoteConflict(id: string | undefined): Note | undefined {
  return useSyncExternalStore(subscribe, () => (id ? conflicts[id] : undefined));
}

/** Resolve a refused save: take the stored version (your draft is dropped) or keep yours (it replaces the stored one — you have seen what it replaces). */
export function resolveNoteConflict(id: string, choice: 'theirs' | 'mine') {
  const theirs = conflicts[id];
  if (!theirs) return;
  const c = { ...conflicts };
  delete c[id];
  conflicts = c;
  const d = dirty.get(id);
  if (choice === 'theirs') {
    if (d?.timer) clearTimeout(d.timer);
    dirty.delete(id);
    cache = { ...cache, [id]: theirs };
  } else if (d) {
    d.base = theirs.updated;
    void flush(id);
  }
  emit();
}

export function useNote(id: string | undefined): Note | undefined {
  return useSyncExternalStore(subscribe, () => (id ? cache[id] : undefined));
}

// Derived, most-recent-first list. Memoized by `cache` identity so the snapshot ref is
// stable between renders (useSyncExternalStore bails out on Object.is equality).
let listFrom: NotesMap = cache;
let listCache: Note[] = Object.values(cache).sort((a, b) => b.updated - a.updated);
function getList(): Note[] {
  if (cache !== listFrom) {
    listFrom = cache;
    listCache = Object.values(cache).sort((a, b) => b.updated - a.updated);
  }
  return listCache;
}
export function useNotesList(): Note[] {
  return useSyncExternalStore(subscribe, getList);
}

export function useNotesCount(): number {
  return useSyncExternalStore(subscribe, () => Object.keys(cache).length);
}

// --- global "all notes" modal visibility (module store; any header can open it) ----------
let modalOpen = false;
const modalListeners = new Set<() => void>();
const emitModal = () => modalListeners.forEach((l) => l());
const subscribeModal = (fn: () => void) => {
  modalListeners.add(fn);
  return () => {
    modalListeners.delete(fn);
  };
};
export function openNotesModal() {
  if (modalOpen) return;
  modalOpen = true;
  emitModal();
}
export function closeNotesModal() {
  if (!modalOpen) return;
  modalOpen = false;
  emitModal();
}
export function useNotesModalOpen(): boolean {
  return useSyncExternalStore(subscribeModal, () => modalOpen);
}
