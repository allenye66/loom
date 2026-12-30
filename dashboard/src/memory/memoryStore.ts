import { useSyncExternalStore } from 'react';

/** Open/closed state of the memory panel (module store: the sidebar button and anything else can open it, optionally on one scope). */
let state: { open: boolean; scope: string | null } = { open: false, scope: null };
const subs = new Set<() => void>();
const emit = () => subs.forEach((f) => f());
export const openMemoryModal = (scope?: string) => {
  state = { open: true, scope: scope ?? state.scope };
  emit();
};
export const closeMemoryModal = () => {
  if (state.open) {
    state = { ...state, open: false };
    emit();
  }
};
export const useMemoryModal = () =>
  useSyncExternalStore(
    (f) => {
      subs.add(f);
      return () => void subs.delete(f);
    },
    () => state,
  );
