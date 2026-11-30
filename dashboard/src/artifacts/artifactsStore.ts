import { useSyncExternalStore } from 'react';

/** Open/closed state of the cross-chat artifacts finder (module store: the sidebar button and the per-chat panel can both open it). */
let open = false;
const subs = new Set<() => void>();
const emit = () => subs.forEach((f) => f());
export const openArtifactsModal = () => {
  if (!open) {
    open = true;
    emit();
  }
};
export const closeArtifactsModal = () => {
  if (open) {
    open = false;
    emit();
  }
};
export const useArtifactsModalOpen = () =>
  useSyncExternalStore(
    (f) => {
      subs.add(f);
      return () => void subs.delete(f);
    },
    () => open,
  );
