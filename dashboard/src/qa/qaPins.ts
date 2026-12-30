import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { toast } from '../ui/toast';

/** A question you marked (a message starting with ★ — `$` at the start of a message types it — or `q:`) and the answer the agent logged for it (D52). */
export interface QaPin {
  id: number;
  n: number; // 1…N within the chat
  question: string;
  asked_at: number; // epoch seconds
  answer: string | null; // null = the agent hasn't logged one yet
  answered_at: number | null;
  answered_by: 'agent' | 'auto' | 'user' | null; // auto = loom used the agent's last message because it logged none
}

interface PinsResponse {
  pins: QaPin[];
}

const key = (id: string) => ['qa-pins', id];

async function call(method: string, url: string, body?: unknown): Promise<any> {
  const r = await fetch(url, { method, headers: body ? { 'Content-Type': 'application/json' } : undefined, body: body ? JSON.stringify(body) : undefined });
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const d = await r.json();
      msg = typeof d.detail === 'string' ? d.detail : msg;
    } catch {
      /* not json */
    }
    throw new Error(msg);
  }
  return r.json();
}

/** The chat's kept questions. Polls (an agent logs its answer on its own schedule): faster while the panel is open. */
export function useQaPins(chatId: string | null | undefined, open: boolean) {
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: key(chatId ?? ''),
    queryFn: () => call('GET', `/api/chats/${chatId}/qa/pins`) as Promise<PinsResponse>,
    enabled: !!chatId,
    refetchInterval: open ? 3000 : 8000,
    refetchOnWindowFocus: true,
  });
  const base = `/api/chats/${chatId}/qa`;
  const refresh = useCallback(() => qc.invalidateQueries({ queryKey: key(chatId ?? '') }), [qc, chatId]);
  const run = useCallback(
    async (fn: () => Promise<unknown>, fail: string) => {
      try {
        await fn();
      } catch (e) {
        toast(`${fail}: ${(e as Error).message}`);
      }
      refresh();
    },
    [refresh],
  );
  const pins = q.data?.pins ?? [];
  return {
    pins,
    waiting: pins.filter((p) => p.answer === null).length,
    loading: q.isLoading,
    edit: (id: number, patch: { question?: string; answer?: string }) => run(() => call('PUT', `${base}/pins/${id}`, patch), 'couldn’t save'),
    remove: (id: number) => run(() => call('DELETE', `${base}/pins/${id}`), 'couldn’t remove'),
  };
}
