import { useQuery, useQueryClient } from '@tanstack/react-query';
import type { Chat } from '../api';
import { toast } from '../ui/toast';
import { useOpenChat } from './openChat';
import { WORKING_WITHIN_S } from './shortcuts';
import { reportState } from './teamModel';
import { toggleTeamFold, useTeamFold } from './teamFold';
import { EyeIcon, EyeOffIcon } from '../ui/icons';

/** Teams (D48) in an open chat's header: a chip saying what the chat is (a lead / a worker / neither — click to make it a lead), and under the header a strip with
 *  a lead's roster (who is working, who needs you, who reported) or a worker's lead. The data is the sidebar's own chat + terminal queries (same keys → shared cache). */

type Term = { chat_id: string; idle_sec: number; needs: boolean };

function useTeamData() {
  const { data: chats } = useQuery({
    queryKey: ['chats', { scope: 'all', tab: 'active', q: '' }],
    queryFn: () => fetch('/api/chats?scope=all&tab=active').then((r) => r.json()).then((d) => d.chats as Chat[]),
    refetchInterval: false, // the sidebar refreshes this query; a header shouldn't poll a second copy
  });
  const { data: terms } = useQuery({
    queryKey: ['terminals'],
    queryFn: () => fetch('/api/terminals').then((r) => r.json()).then((d) => d.terminals as Term[]),
    refetchInterval: 2000,
  });
  return { chats: chats ?? [], termById: new Map((terms ?? []).map((t) => [t.chat_id, t])) };
}

const titleOf = (c: Chat) => c.name || c.display_title || c.id.slice(0, 8);

async function patch(id: string, body: Record<string, unknown>): Promise<string | null> {
  const r = await fetch(`/api/chats/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).catch(() => null);
  if (r && r.ok) return null;
  return (await r?.json().catch(() => null))?.detail ?? 'couldn’t save that';
}

export function TeamChip({ chatId }: { chatId?: string }) {
  const qc = useQueryClient();
  const { chats } = useTeamData();
  const open = useOpenChat();
  if (!chatId) return null;
  const me = chats.find((c) => c.id === chatId);
  if (!me) return null;
  const lead = me.reports_to ? chats.find((c) => c.id === me.reports_to) : undefined;
  const workers = chats.filter((c) => c.reports_to === chatId);
  const refresh = () => void qc.invalidateQueries({ queryKey: ['chats'] });
  const set = async (body: Record<string, unknown>, ok: string) => {
    const err = await patch(chatId, body);
    if (err) toast(err, { kind: 'err' });
    else toast(ok);
    refresh();
  };
  if (me.reports_to) {
    return (
      <button
        data-testid="team-chip-worker"
        onClick={() => lead && open({ resume: lead.id, cwd: lead.cwd ?? undefined, title: titleOf(lead), agent: lead.agent ?? undefined })}
        title={lead ? `this chat reports to “${titleOf(lead)}” — click to open it` : 'this chat reports to a lead that is archived or in another list'}
        className="px-2 py-0.5 rounded border border-edge text-muted hover:text-ink inline-flex items-center gap-1.5"
      >
        ↑ reports to {lead ? titleOf(lead) : me.reports_to.slice(0, 8)}
      </button>
    );
  }
  if (workers.length || me.lead) {
    return (
      <button
        data-testid="team-chip-lead"
        onClick={() => {
          if (!workers.length) void set({ lead: false }, 'no longer a lead');
        }}
        title={
          workers.length
            ? `lead of ${workers.length} direct report${workers.length === 1 ? '' : 's'} — the user talks to a lead; its workers report back with \`loom report\``
            : 'a lead with no workers yet: chats it spawns will report back to it. Click to unmark.'
        }
        className="px-2 py-0.5 rounded border border-accent-dim text-accent inline-flex items-center gap-1.5"
      >
        ⚑ lead{workers.length ? ` · ${workers.length}` : ''}
      </button>
    );
  }
  return (
    <button
      data-testid="team-chip-make-lead"
      onClick={() => void set({ lead: true }, 'marked as a lead — chats this agent spawns now report back to it')}
      title="make this chat a LEAD: it's the one you talk to; chats it spawns report back to it, nest under it in the sidebar, and can be hidden"
      className="px-2 py-0.5 rounded border border-edge text-muted/60 hover:text-ink"
    >
      ⚑ make lead
    </button>
  );
}

export function TeamStrip({ chatId }: { chatId: string }) {
  const qc = useQueryClient();
  const { chats, termById } = useTeamData();
  const open = useOpenChat();
  const folded = useTeamFold().has(chatId);
  const me = chats.find((c) => c.id === chatId);
  const workers = chats.filter((c) => c.reports_to === chatId);
  const lead = me?.reports_to ? chats.find((c) => c.id === me.reports_to) : undefined;
  if (!me || (!workers.length && !me.reports_to)) return null;
  const state = (c: Chat): { dot: string; text: string; tone: string } => {
    const t = termById.get(c.id);
    const rs = reportState({ lastReport: c.last_report, lastActive: c.last_active });
    if (t && t.idle_sec >= WORKING_WITHIN_S) {
      if (rs === 'done') return { dot: 'bg-ok', text: '✓ done', tone: 'text-ok' };
      if (rs === 'blocked') return { dot: 'bg-warn', text: '⚠ blocked', tone: 'text-warn' };
    }
    if (!t) return { dot: 'bg-muted/40', text: 'stopped', tone: 'text-muted' };
    if (t.idle_sec < WORKING_WITHIN_S) return { dot: 'bg-accent animate-pulse', text: 'working', tone: 'text-accent' };
    return t.needs ? { dot: 'bg-muted/60', text: 'waiting', tone: 'text-muted' } : { dot: 'bg-muted/40', text: 'idle', tone: 'text-muted' };
  };
  const go = (c: Chat) => open({ resume: c.id, cwd: c.cwd ?? undefined, title: titleOf(c), agent: c.agent ?? undefined });
  if (!workers.length) {
    // a worker: say who it reports to, and let it stop
    const rep = me.last_report;
    return (
      <div className="flex items-center gap-2 px-3 py-1 text-[11px] border-b border-edge bg-surface-2/20" data-testid="team-strip-worker">
        <span className="text-muted shrink-0">worker for</span>
        {lead ? (
          <button onClick={() => go(lead)} className="text-accent hover:underline truncate">{titleOf(lead)}</button>
        ) : (
          <span className="text-muted truncate">{me.reports_to?.slice(0, 8)} (archived or elsewhere)</span>
        )}
        {rep && <span className="text-muted truncate" title={rep.text}>· last report{rep.status ? ` (${rep.status})` : ''}: {rep.text}</span>}
        <button
          onClick={async () => {
            const err = await patch(chatId, { reports_to: '' });
            if (err) toast(err, { kind: 'err' });
            void qc.invalidateQueries({ queryKey: ['chats'] });
          }}
          title="stop reporting to this lead — back to an ordinary chat"
          className="ml-auto px-2 py-0.5 rounded border border-edge text-muted hover:text-ink shrink-0"
        >
          release
        </button>
      </div>
    );
  }
  const shown = workers.slice(0, 10);
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-1 text-[11px] border-b border-edge bg-surface-2/20" data-testid="team-strip-lead">
      <span className="text-accent shrink-0">⚑ direct reports</span>
      {shown.map((c) => {
        const s = state(c);
        const rep = c.last_report;
        return (
          <button
            key={c.id}
            onClick={() => go(c)}
            data-testid={`team-worker-${c.id}`}
            title={`${titleOf(c)} — ${s.text.replace(/^[✓⚠] /, '')}${rep ? `\nlast report${rep.status ? ` (${rep.status})` : ''}: ${rep.text}` : '; no report yet'}`}
            className="inline-flex items-center gap-1.5 text-ink hover:underline min-w-0"
          >
            <span className={`inline-block w-1.5 h-1.5 rounded-full shrink-0 ${s.dot}`} />
            <span className="truncate max-w-[10rem]">{titleOf(c)}</span>
          </button>
        );
      })}
      {workers.length > shown.length && <span className="text-muted">+{workers.length - shown.length} more</span>}
      <button
        onClick={() => toggleTeamFold(chatId)}
        data-testid="team-fold-header"
        data-folded={folded ? '1' : '0'}
        title={folded ? 'show these chats in the sidebar again' : 'hide these chats in the sidebar (this lead’s row keeps their status)'}
        className={`ml-auto shrink-0 inline-flex items-center gap-1 px-2 py-0.5 rounded border ${folded ? 'border-accent/50 text-accent' : 'border-edge text-muted hover:text-ink'}`}
      >
        {folded ? <EyeOffIcon size={11} /> : <EyeIcon size={11} />}
        {folded ? `show ${workers.length} in sidebar` : `hide ${workers.length} in sidebar`}
      </button>
    </div>
  );
}
