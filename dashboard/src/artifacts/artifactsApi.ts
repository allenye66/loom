import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from '../ui/toast';

/** What a chat produced — HTML reports, published claude.ai artifacts/docs, decks, PDFs, preview URLs (core/artifacts.py, D34). */
export type Artifact = {
  id: number;
  chat_id: string;
  ref: string; // https URL, or the absolute path where the file was made
  ref_type: 'url' | 'file';
  kind: string;
  title: string;
  description: string;
  source: 'user' | 'agent' | 'haiku' | 'tool';
  created: number;
  updated: number;
  size: number;
  missing: boolean; // file gone from disk AND no stored copy
  has_copy: boolean; // loom keeps a durable copy under ~/.loom/artifacts/
  // added by the cross-chat list:
  chat_name?: string;
  repo?: string | null;
  archived?: boolean;
  cwd?: string | null;
  agent?: 'claude' | 'codex' | 'grok' | null;
  chat_known?: boolean;
};

async function req<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const r = await fetch('/api' + path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `HTTP ${r.status}`);
  return r.json();
}

/** One chat's artifacts. `scan` asks the server to look for new ones in the transcript first (cheap, throttled) — set it while the panel is open. */
export function useChatArtifacts(chatId: string | null | undefined, scan: boolean) {
  return useQuery({
    queryKey: ['artifacts', chatId, scan],
    queryFn: () => req<{ artifacts: Artifact[] }>(`/chats/${chatId}/artifacts${scan ? '?scan=true' : ''}`).then((d) => d.artifacts),
    enabled: !!chatId,
    refetchInterval: scan ? 12_000 : 30_000,
    staleTime: 5_000,
  });
}

export function useArtifactActions(chatId?: string | null) {
  const qc = useQueryClient();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ['artifacts'] });
  };
  const add = useMutation({
    mutationFn: (v: { ref: string; title?: string; description?: string }) => req<Artifact>(`/chats/${chatId}/artifacts`, 'POST', v),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: (id: number) => req(`/artifacts/${id}`, 'DELETE'),
    onSuccess: refresh,
  });
  const openLocal = async (a: Artifact, reveal = false) => {
    try {
      await req(`/artifacts/${a.id}/open?reveal=${reveal}`, 'POST');
    } catch (e) {
      toast(e instanceof Error ? e.message : 'couldn’t open it', { kind: 'err' });
    }
  };
  return { add, remove, openLocal };
}

/** Where a click on the artifact goes: a URL as-is; a file from loom's sandboxed stored copy. Null if there's nothing to open. */
export const artifactHref = (a: Artifact): string | null =>
  a.ref_type === 'url' ? a.ref : a.has_copy ? `/api/artifacts/${a.id}/file` : null;

export const copyArtifact = (a: Artifact) => {
  void navigator.clipboard?.writeText(a.ref).then(
    () => toast(a.ref_type === 'url' ? 'link copied' : 'path copied', { kind: 'ok' }),
    () => toast('couldn’t copy — select the text manually', { kind: 'err' }),
  );
};

/** Short label + tone for the kind pill. */
export const KIND: Record<string, { label: string; tone: string }> = {
  html: { label: 'html', tone: 'border-accent-dim text-accent bg-accent/10' },
  'claude-artifact': { label: 'artifact', tone: 'border-accent-dim text-accent bg-accent/10' },
  doc: { label: 'doc', tone: 'border-ok/40 text-ok bg-ok/10' },
  slides: { label: 'deck', tone: 'border-warn/40 text-warn bg-warn/10' },
  sheet: { label: 'sheet', tone: 'border-ok/40 text-ok bg-ok/10' },
  pdf: { label: 'pdf', tone: 'border-bad/40 text-bad bg-bad/10' },
  image: { label: 'image', tone: 'border-edge text-muted' },
  markdown: { label: 'md', tone: 'border-edge text-muted' },
  data: { label: 'data', tone: 'border-edge text-muted' },
  design: { label: 'design', tone: 'border-warn/40 text-warn bg-warn/10' },
  link: { label: 'link', tone: 'border-edge text-muted' },
  file: { label: 'file', tone: 'border-edge text-muted' },
  other: { label: 'other', tone: 'border-edge text-muted' },
};
export const kindOf = (k: string) => KIND[k] ?? KIND.other;

export function ago(sec: number): string {
  const s = Date.now() / 1000 - sec;
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s < 86400 * 30) return `${Math.floor(s / 86400)}d ago`;
  return new Date(sec * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: s > 86400 * 300 ? 'numeric' : undefined });
}

export function bytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** Who logged it, in words a person would use. */
export const SOURCE_LABEL: Record<Artifact['source'], string> = {
  user: 'added by you',
  agent: 'logged by the agent',
  haiku: 'found in the summary',
  tool: 'detected automatically',
};
