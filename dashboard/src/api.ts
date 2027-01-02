import { keepPreviousData, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';

const BASE = '/api';

export type Ports = {
  offset: number;
  backend: number;
  frontend: number;
};
export type ServiceProc = { name: string; pid?: number | null; port?: number | null; healthy: boolean; health_url?: string | null };
export type Git = { branch?: string; dirty?: boolean; ahead?: number; behind?: number };
export type TestRun = { running: boolean; exit_code: number | null; command?: string } | null;
export type AgentId = 'claude' | 'grok' | 'codex';
/** A chat stopped on an API error (or a crashed agent process) that loom is retrying / gave up on / won't retry (core/recovery.py, D45). */
export type Recovery = {
  status: 'retrying' | 'nudged' | 'gave_up' | 'blocked';
  kind: 'transient' | 'unknown' | 'crash' | 'usage' | 'auth' | 'model' | 'context' | 'other';
  label: string; // "529 overloaded", "weekly limit", "connection lost mid-response"
  text: string;
  attempts: number;
  max: number;
  next_in: number | null; // seconds until the next automatic retry (as of the poll)
  reset: string | null; // a usage limit's reset time, as Claude printed it
  advice: string;
  since: number;
  can_retry: boolean;
};
/** A worktree's `.loom.yaml` `setup:` run (core/setuprun.py). `running` while it installs; the chat is usable meanwhile. */
export type SetupStatus = {
  status: 'running' | 'done' | 'failed' | 'timeout' | 'interrupted';
  started_at: number; // epoch seconds
  finished_at?: number | null;
  step: number; // 1-based step running / last run
  total: number;
  command?: string | null; // the step running (or last run)
  message?: string | null; // why it failed / timed out / was interrupted
  exit_code?: number | null;
  log_path?: string | null;
  elapsed_s?: number;
};

export type Task = {
  id: string;
  repo: string;
  repo_root: string;
  branch: string;
  base_branch: string;
  worktree_path: string;
  state: string;
  ports: Ports | null;
  services: ServiceProc[];
  note?: string | null;
  git?: Git;
  test?: TestRun;
  chat_archived?: boolean;
  chat_id?: string | null;
  chat_mode?: 'chat' | 'terminal' | null; // locked surface for this task's chat (null = unchosen)
  chat_agent?: AgentId | null; // locked CLI for this task's chat
  setup?: SetupStatus | null; // null/absent when the repo has no `setup:`
};
export type Repo = { name: string; root: string; base_branch: string; hidden?: boolean };
export type Check = { name: string; ok: boolean; hint: string };

async function jget<T>(path: string): Promise<T> {
  const r = await fetch(BASE + path);
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}
async function jsend<T>(path: string, method: string, body?: unknown): Promise<T> {
  const r = await fetch(BASE + path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) {
    const detail = await r.json().catch(() => ({ detail: r.statusText }));
    throw new Error(detail.detail ?? r.statusText);
  }
  return r.json();
}

export const useTasks = () =>
  useQuery({ queryKey: ['tasks'], queryFn: () => jget<{ tasks: Task[] }>('/tasks').then((d) => d.tasks) });

// One cached list holds every registered project (hidden ones carry `hidden: true`); the hooks below
// slice it. Hiding is reversible and deletes/stops nothing — see core/repos.py.
const allReposQuery = {
  queryKey: ['repos'],
  queryFn: () => jget<{ repos: Repo[] }>('/repos?include_hidden=true').then((d) => d.repos),
  refetchInterval: false as const,
};
const visibleRepos = (rs: Repo[]) => rs.filter((r) => !r.hidden);
const hiddenRepos = (rs: Repo[]) => rs.filter((r) => r.hidden);
const hiddenNames = (rs: Repo[]) => new Set(rs.filter((r) => r.hidden).map((r) => r.name));
/** The projects the dashboard lists (hidden ones excluded). */
export const useRepos = () => useQuery({ ...allReposQuery, select: visibleRepos });
/** Projects the user hid — the restore list. */
export const useHiddenRepos = () => useQuery({ ...allReposQuery, select: hiddenRepos });
/** Names of hidden projects, to keep their chats out of ⌘K / the sidebar / notifications. */
const NO_NAMES = new Set<string>(); // stable identity while loading, so effects/memos keyed on it don't churn
export const useHiddenRepoNames = () => useQuery({ ...allReposQuery, select: hiddenNames }).data ?? NO_NAMES;

export const useDoctor = () =>
  useQuery({
    queryKey: ['doctor'],
    queryFn: () => jget<{ checks: Check[] }>('/doctor').then((d) => d.checks),
    refetchInterval: 15000,
  });

/** Tail a task log (service name or `test`). Efficient end-of-file read on the server. */
export const getLogs = (id: string, kind = 'test', lines = 2000) =>
  jget<{ log: string; offset: number; size: number; path: string; truncated?: boolean; exists: boolean }>(
    `/tasks/${id}/logs?kind=${encodeURIComponent(kind)}&lines=${lines}`,
  );

export type LogKindInfo = {
  kind: string;
  source: string;
  exists: boolean;
  size: number;
  mtime: number | null;
  path: string;
};

export const getLogKinds = (id: string) =>
  jget<{ kinds: LogKindInfo[] }>(`/tasks/${id}/logs/kinds`).then((d) => d.kinds);

export const clearTaskLogs = (id: string, kind: string) =>
  jsend<{ ok: boolean }>(`/tasks/${id}/logs?kind=${encodeURIComponent(kind)}`, 'DELETE');

export function useTaskActions() {
  const qc = useQueryClient();
  const invTasks = () => qc.invalidateQueries({ queryKey: ['tasks'] });
  return {
    create: useMutation({
      mutationFn: (b: { repo_root: string; branch: string; base_branch?: string; agent?: AgentId; category?: string }) =>
        jsend<Task>('/tasks', 'POST', b),
      onSuccess: invTasks,
    }),
    // Optimistic: the task and its chat vanish from the cached lists at once (a forced removal is
    // also backgrounded server-side), and come back if the request fails.
    remove: useMutation({
      mutationFn: (v: { id: string; force?: boolean }) =>
        jsend(`/tasks/${v.id}${v.force ? '?force=true' : ''}`, 'DELETE'),
      onMutate: async (v) => {
        await Promise.all([qc.cancelQueries({ queryKey: ['tasks'] }), qc.cancelQueries({ queryKey: ['chats'] })]);
        const chats = qc.getQueriesData<Chat[]>({ queryKey: ['chats'] });
        const tasks = qc.getQueryData<Task[]>(['tasks']);
        for (const [key, list] of chats)
          if (Array.isArray(list)) qc.setQueryData(key, list.filter((c) => c.task !== v.id));
        if (tasks) qc.setQueryData(['tasks'], tasks.filter((t) => t.id !== v.id));
        return { chats, tasks };
      },
      onError: (_e, _v, ctx) => {
        if (!ctx) return;
        for (const [key, list] of ctx.chats) qc.setQueryData(key, list);
        if (ctx.tasks) qc.setQueryData(['tasks'], ctx.tasks);
      },
      onSettled: () => {
        invTasks();
        qc.invalidateQueries({ queryKey: ['chats'] });
      },
    }),
    test: useMutation({
      mutationFn: (v: { id: string; pytest_args?: string }) =>
        jsend(`/tasks/${v.id}/test`, 'POST', { pytest_args: v.pytest_args ?? '' }),
      onSuccess: invTasks,
    }),
    start: useMutation({
      mutationFn: (v: { id: string; only?: string[] }) =>
        jsend(`/tasks/${v.id}/start${v.only?.length ? `?only=${v.only.join(',')}` : ''}`, 'POST'),
      onSuccess: invTasks,
    }),
    stop: useMutation({ mutationFn: (id: string) => jsend(`/tasks/${id}/stop`, 'POST'), onSuccess: invTasks }),
    // Run the worktree's `setup:` again (after a failure / timeout / a loom restart that interrupted it).
    rerunSetup: useMutation({ mutationFn: (id: string) => jsend(`/tasks/${id}/setup`, 'POST'), onSuccess: invTasks }),
    addRepo: useMutation({
      mutationFn: (root: string) => jsend<Repo>('/repos', 'POST', { root }),
      onSuccess: () => qc.invalidateQueries({ queryKey: ['repos'] }),
    }),
    // Optimistic: the project leaves (or rejoins) the lists at once; rolled back if the request fails.
    setRepoHidden: useMutation({
      mutationFn: (v: { name: string; hidden: boolean }) =>
        jsend<Repo>(`/repos/${encodeURIComponent(v.name)}`, 'PATCH', { hidden: v.hidden }),
      onMutate: async (v) => {
        await qc.cancelQueries({ queryKey: ['repos'] });
        const prev = qc.getQueryData<Repo[]>(['repos']);
        if (prev) qc.setQueryData(['repos'], prev.map((r) => (r.name === v.name ? { ...r, hidden: v.hidden || undefined } : r)));
        return { prev };
      },
      onError: (_e, _v, ctx) => ctx?.prev && qc.setQueryData(['repos'], ctx.prev),
      onSettled: () => qc.invalidateQueries({ queryKey: ['repos'] }),
    }),
  };
}

// --- chats / sessions --------------------------------------------------------
export type Chat = {
  id: string;
  title?: string | null;
  display_title: string;
  preview?: string | null;
  first_prompt?: string | null;
  branch?: string | null;
  cwd?: string | null;
  prs: (number | string)[];
  pr_repo?: string | null;
  pr_manual?: number | null;
  pr_mentions?: number[]; // PRs the agent only mentioned (search finds them, ranked below PRs the chat is tied to)
  created?: string | null;
  last_active: number;
  n_user: number;
  n_assistant: number;
  repo?: string | null;
  task?: string | null;
  name?: string | null;
  muted?: boolean; // no desktop notifications / attention badge
  category?: string | null; // the sidebar group (a category id) — set by GET /chats
  category_name?: string | null;
  tags: string[];
  description?: string | null;
  starred: boolean;
  archived: boolean;
  hidden: boolean;
  mode?: 'chat' | 'terminal' | null;
  agent?: AgentId | null;
  // Teams (D48): the lead this chat's work goes back to, whether it is marked a lead, and the newest `loom report` it sent.
  reports_to?: string | null;
  lead?: boolean;
  last_report?: { at: number; status?: 'done' | 'blocked' | 'progress' | null; text: string } | null;
};

export type ChatQuery = { repo?: string; scope: string; tab: string; q?: string; starred?: boolean };

export const useChats = (params: ChatQuery) =>
  useQuery({
    queryKey: ['chats', params],
    queryFn: () => {
      const qs = new URLSearchParams();
      if (params.repo) qs.set('repo', params.repo);
      qs.set('scope', params.scope);
      qs.set('tab', params.tab);
      if (params.q) qs.set('q', params.q);
      if (params.starred) qs.set('starred', 'true');
      return jget<{ chats: Chat[] }>(`/chats?${qs.toString()}`).then((d) => d.chats);
    },
  });

export const useTrash = () =>
  useQuery({ queryKey: ['chats-trash'], queryFn: () => jget<{ trash: string[] }>('/chats-trash').then((d) => d.trash) });

// --- Claude Code subscription usage (from the statusLine hook; see loom/server/api.py) -------
export type UsageWindow = { used_percentage: number; resets_at?: number | null } | null;
export type Usage = {
  available: boolean;
  five_hour?: UsageWindow;
  seven_day?: UsageWindow;
  model?: string | null;
  updated?: number | null;
};

export const useUsage = () =>
  useQuery({
    queryKey: ['usage'],
    queryFn: () => jget<Usage>('/usage'),
    refetchInterval: 20000,
  });

// --- This machine: CPU, memory, disk, and what holds the memory (loom/core/sysstat.py, D55) ----
export type SystemStats = {
  supported: boolean; // false off macOS
  at?: number;
  cpu?: { cores: number; busy_pct: number | null; load: number[] };
  memory?: {
    total: number;
    used: number; // app + wired + compressed, as Activity Monitor counts it (file cache is not "used")
    app: number;
    wired: number;
    compressed: number;
    cached: number;
    swap_used: number;
    swap_total: number;
    pressure: 'normal' | 'warn' | 'critical'; // the kernel's own level
  };
  disk?: { total: number; free: number };
  chats?: {
    count: number; // chats whose agent is running
    mem: number; // their agents and helpers only — the dev servers are in dev_servers
    top: {
      chat_id: string;
      name?: string | null;
      running: boolean; // false: the agent is closed but its task's dev servers are still up
      mem: number; // agent_mem + stack_mem
      agent_mem: number;
      stack_mem: number;
      cpu_pct: number;
      procs: number;
    }[];
  };
  dev_servers?: { mem: number; procs: number }; // everything this loom server spawned that is not an agent
  apps?: { name: string; mem: number; procs: number }[];
};

/** Every 15 s, every 5 s while its popover is open. No retries: a loom server that predates /system
 *  answers 404 once and the chip simply stays hidden. */
export const useSystem = (watching: boolean) =>
  useQuery({
    queryKey: ['system'],
    queryFn: () => jget<SystemStats>('/system'),
    refetchInterval: watching ? 5000 : 15000,
    retry: false,
  });

// Model-written status brief for a chat (loom/core/briefs.py): goal, status, working vs idle
// time, phase timeline, who decided what. Generated by a headless Haiku call, cached server-side.
export type BriefStatus = 'on track' | 'possibly drifted' | 'blocked' | 'waiting on you' | 'done';
export type Brief = {
  goal: string;
  status: BriefStatus;
  reason: string;
  time: { span: string; active: string; idle: string; note: string };
  phases: { start: string; end: string; idle: boolean; text: string }[];
  decisions: { by: 'you' | 'agent'; text: string }[];
  unasked: string[];
  needs_you: string;
};
export type BriefState = {
  supported: boolean; // false = no Claude transcript (codex/grok, or nothing sent yet)
  brief: Brief | null;
  generated_at: number | null;
  cost_usd: number | null;
  total_cost_usd: number | null;
  duration_ms: number | null;
  error: string | null;
  stale: boolean; // transcript grew since this brief
  running: boolean;
};

/** `auto` = the status panel is open → the server regenerates when due (turn ended, or 10 min
 *  of new work). Closed, it only reads the cache, so the header dot costs nothing. */
export const useBrief = (chatId: string | null | undefined, auto: boolean) =>
  useQuery({
    queryKey: ['brief', chatId, auto],
    queryFn: () => jget<BriefState>(`/chats/${chatId}/brief${auto ? '?auto=1' : ''}`),
    enabled: !!chatId,
    placeholderData: keepPreviousData, // no grey flash on the header dot when the panel toggles
    refetchInterval: (q) => (q.state.data?.running ? 3000 : auto ? 15000 : 60000),
  });

export function useRefreshBrief(chatId: string | null | undefined) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => jsend<BriefState>(`/chats/${chatId}/brief`, 'POST'),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['brief', chatId] }),
  });
}

type ChatPatch = Partial<Pick<Chat,'starred' | 'archived' | 'hidden' | 'muted' | 'name' | 'tags' | 'description' | 'mode'>>;

/** Move a chat between the cached active / archived lists right away (the sidebar's rows
 *  disappear the instant you click, not when the server answers). Returns what it overwrote. */
export function moveChatInCache(qc: QueryClient, id: string, archived: boolean) {
  const lists = qc.getQueriesData<Chat[]>({ queryKey: ['chats'] });
  const chat = lists.flatMap(([, l]) => (Array.isArray(l) ? l : [])).find((c) => c.id === id);
  for (const [key, list] of lists) {
    if (!Array.isArray(list)) continue;
    const f = (key[1] ?? {}) as Partial<ChatQuery>;
    let next = list;
    if (f.tab === (archived ? 'active' : 'archived')) next = list.filter((c) => c.id !== id); // leaves this tab
    else if (f.tab === (archived ? 'archived' : 'active') && chat && !list.some((c) => c.id === id)) {
      // arrives in this tab — unless the list is a filtered view it wouldn't belong in
      if (!f.q && !f.starred && (!f.repo || f.repo === chat.repo)) next = [{ ...chat, archived }, ...list];
    } else if (list.some((c) => c.id === id)) next = list.map((c) => (c.id === id ? { ...c, archived } : c));
    if (next !== list) qc.setQueryData(key, next);
  }
  return lists;
}

export function useChatActions() {
  const qc = useQueryClient();
  const inv = () => qc.invalidateQueries({ queryKey: ['chats'] });
  return {
    // Archive / unarchive is optimistic: the lists update at once and roll back if the request fails.
    patch: useMutation({
      mutationFn: (v: { id: string; patch: ChatPatch }) => jsend(`/chats/${v.id}`, 'PATCH', v.patch),
      onMutate: async (v) => {
        if (v.patch.archived === undefined) return undefined;
        await qc.cancelQueries({ queryKey: ['chats'] }); // an in-flight refetch would undo the move
        return { before: moveChatInCache(qc, v.id, v.patch.archived) };
      },
      onError: (_e, _v, ctx) => {
        for (const [key, list] of ctx?.before ?? []) qc.setQueryData(key, list);
      },
      onSettled: inv,
    }),
    remove: useMutation({ mutationFn: (id: string) => jsend(`/chats/${id}`, 'DELETE'), onSuccess: inv }),
    restore: useMutation({
      mutationFn: (id: string) => jsend(`/chats/${id}/restore`, 'POST'),
      onSuccess: () => qc.invalidateQueries({ queryKey: ['chats'] }),
    }),
  };
}

