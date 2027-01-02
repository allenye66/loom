import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useSystem, type Chat, type SystemStats } from '../api';
import { useChatShell, useOpenChat } from '../chat/openChat';
import { useMenuAlign } from '../term/useMenuAlign';

type Level = 0 | 1 | 2; // fine · tight · out
const TEXT = ['text-ok', 'text-warn', 'text-bad'] as const;
const FILL = ['bg-ok', 'bg-warn', 'bg-bad'] as const;

type Memory = NonNullable<SystemStats['memory']>;
type Disk = NonNullable<SystemStats['disk']>;

// Memory in binary GB (a "48 GB" Mac has 48 × 2^30 bytes); disk in decimal GB, as Finder shows it.
const memGb = (bytes: number) => {
  const g = bytes / 2 ** 30;
  return g >= 10 ? g.toFixed(0) : g.toFixed(1);
};
const diskGb = (bytes: number) => (bytes / 1e9).toFixed(0);
const pct = (part: number, whole: number) => (whole > 0 ? Math.round((part / whole) * 100) : 0);

// When a number turns amber, then red. Memory follows the kernel's own pressure level as well as the
// share in use: on 2027-01-01 this Mac was unusable at 96% used while the kernel still said "normal".
const cpuLevel = (busy: number): Level => (busy >= 95 ? 2 : busy >= 80 ? 1 : 0);
const memLevel = (m: Memory): Level => {
  const used = pct(m.used, m.total);
  if (m.pressure === 'critical' || used >= 92) return 2;
  if (m.pressure === 'warn' || used >= 80) return 1;
  return 0;
};
const diskLevel = (d: Disk): Level => {
  const free = pct(d.free, d.total);
  return free < 5 ? 2 : free < 10 ? 1 : 0;
};

function Meter({ label, value, detail, share, level }: { label: string; value: ReactNode; detail?: ReactNode; share: number; level: Level }) {
  return (
    <div className="px-3 py-2">
      <div className="flex items-baseline gap-2">
        <span className="text-[10px] mono uppercase tracking-wider text-muted w-14 shrink-0">{label}</span>
        <span className={`text-[12px] mono ${TEXT[level]}`}>{value}</span>
      </div>
      <div className="mt-1.5 h-1 rounded-full bg-surface-2 overflow-hidden">
        <div className={`h-full rounded-full ${FILL[level]}`} style={{ width: `${Math.max(1, Math.min(100, share))}%` }} />
      </div>
      {detail && <div className="mt-1 text-[10.5px] mono text-muted">{detail}</div>}
    </div>
  );
}

/** `cpu 17% · mem 71% · disk 80G` in the chat header, color-coded, next to the usage chip. Click for the
 *  detail: the three meters, what holds the memory (loom's chats, its dev servers, the biggest apps) and the
 *  chats by memory, each with its own dev servers counted in — click one to go to it. Numbers are the
 *  kernel's (loom/core/sysstat.py, D55).
 *  Renders nothing off macOS, or against a loom server that predates /api/system. */
export function SystemChip() {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const align = useMenuAlign(open, box, 416);
  const { data } = useSystem(open);
  const openChat = useOpenChat();
  const activeId = useChatShell().active?.resume;

  // The palette's own query (same key, so it is usually cached already): a chat row is what opening one needs.
  const { data: chats } = useQuery({
    queryKey: ['chats', { scope: 'all', tab: 'active', q: '' }],
    queryFn: () =>
      fetch('/api/chats?scope=all&tab=active')
        .then((r) => r.json())
        .then((d) => d.chats as Chat[]),
    enabled: open,
    refetchInterval: false as const,
  });

  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', away);
    window.addEventListener('keydown', esc);
    return () => {
      document.removeEventListener('mousedown', away);
      window.removeEventListener('keydown', esc);
    };
  }, [open]);

  if (!data?.supported || !data.cpu || !data.memory || !data.disk) return null;
  const { cpu, memory, disk } = data;
  const busy = Math.round(cpu.busy_pct ?? 0);
  const memUsed = pct(memory.used, memory.total);
  const levels = { cpu: cpuLevel(busy), mem: memLevel(memory), disk: diskLevel(disk) };
  const dot = <span className="text-muted/40">·</span>;

  // One list of what holds the memory: loom's chats as one line, its dev servers, then the biggest apps.
  const holders = [
    { name: `${data.chats?.count ?? 0} loom chats: agents + helpers`, mem: data.chats?.mem ?? 0 },
    { name: `dev servers loom started (${data.dev_servers?.procs ?? 0})`, mem: data.dev_servers?.mem ?? 0 },
    ...(data.apps ?? []).map((a) => ({ name: a.name, mem: a.mem })),
  ]
    .filter((h) => h.mem > 0)
    .sort((a, b) => b.mem - a.mem);
  const byId = new Map((chats ?? []).map((c) => [c.id, c]));

  return (
    <div ref={box} className="relative shrink-0">
      <button
        onClick={() => setOpen((v) => !v)}
        title={
          `This machine · cpu ${busy}% busy (load ${cpu.load[0]}, ${cpu.cores} cores)` +
          ` · memory ${memGb(memory.used)} of ${memGb(memory.total)} GB, swap ${memGb(memory.swap_used)} GB` +
          ` · disk ${diskGb(disk.free)} GB free — click for what holds the memory`
        }
        className={`text-[10.5px] mono border rounded px-2 py-0.5 inline-flex items-center gap-1.5 ${
          open ? 'border-accent-dim bg-accent/10' : 'border-edge hover:border-muted/60'
        }`}
      >
        <span className={TEXT[levels.cpu]}>cpu {busy}%</span>
        {dot}
        <span className={TEXT[levels.mem]}>mem {memUsed}%</span>
        <span className="contents @max-3xl:hidden">
          {dot}
          <span className={TEXT[levels.disk]}>disk {diskGb(disk.free)}G</span>
        </span>
      </button>

      {open && (
        <div
          className={`absolute ${align === 'right' ? 'right-0' : 'left-0'} top-full mt-1.5 w-[26rem] max-w-[92vw] max-h-[76vh] z-50 rounded-lg border border-edge bg-surface shadow-2xl flex flex-col overflow-hidden`}
        >
          <div className="px-3 py-2 border-b border-edge text-[11px] mono text-accent shrink-0">this machine</div>
          <div className="overflow-y-auto thin-scroll divide-y divide-edge">
            <div>
              <Meter
                label="cpu"
                level={levels.cpu}
                share={busy}
                value={`${busy}% busy`}
                detail={`load ${cpu.load.join(' · ')} on ${cpu.cores} cores`}
              />
              <Meter
                label="memory"
                level={levels.mem}
                share={memUsed}
                value={`${memGb(memory.used)} of ${memGb(memory.total)} GB`}
                detail={
                  <>
                    apps {memGb(memory.app)} · system {memGb(memory.wired)} · compressed {memGb(memory.compressed)} · swap{' '}
                    {memGb(memory.swap_used)} of {memGb(memory.swap_total)} GB
                    {memory.pressure !== 'normal' && <span className={TEXT[levels.mem]}> · pressure {memory.pressure}</span>}
                  </>
                }
              />
              <Meter
                label="disk"
                level={levels.disk}
                share={100 - pct(disk.free, disk.total)}
                value={`${diskGb(disk.free)} GB free`}
                detail={`of ${diskGb(disk.total)} GB`}
              />
            </div>

            <div className="py-2">
              <div className="px-3 pb-1 text-[10px] mono uppercase tracking-wider text-muted">what holds the memory</div>
              {holders.map((h) => (
                <div key={h.name} className="px-3 py-1 flex items-center gap-2 text-[11.5px]">
                  <span className="truncate flex-1 text-ink">{h.name}</span>
                  <span className="w-20 h-1 rounded-full bg-surface-2 overflow-hidden shrink-0">
                    <span className="block h-full bg-accent-dim" style={{ width: `${Math.min(100, pct(h.mem, memory.total))}%` }} />
                  </span>
                  <span className="mono text-muted w-14 text-right shrink-0">{memGb(h.mem)} GB</span>
                </div>
              ))}
            </div>

            {(data.chats?.top.length ?? 0) > 0 && (
              <div className="py-2">
                <div className="px-3 pb-1 text-[10px] mono uppercase tracking-wider text-muted">chats, biggest first</div>
                {data.chats!.top.map((row) => {
                  const chat = byId.get(row.chat_id);
                  const title = chat?.name || chat?.display_title || row.name || row.chat_id.slice(0, 8);
                  const here = row.chat_id === activeId;
                  return (
                    <button
                      key={row.chat_id}
                      disabled={!chat || here}
                      onClick={() => {
                        if (!chat) return;
                        openChat({ resume: chat.id, cwd: chat.cwd ?? undefined, title, mode: chat.mode ?? undefined, agent: chat.agent ?? undefined });
                        setOpen(false);
                      }}
                      title={chat && !here ? 'go to this chat' : undefined}
                      className="w-full px-3 py-1 flex items-center gap-2 text-left text-[11.5px] enabled:hover:bg-surface-2"
                    >
                      <span className={`truncate flex-1 ${here ? 'text-accent' : 'text-ink'}`}>
                        {title}
                        {here && <span className="text-muted"> · this chat</span>}
                      </span>
                      {!row.running && <span className="mono text-[10.5px] text-warn shrink-0">closed, servers still up</span>}
                      {row.running && row.stack_mem > 0 && (
                        <span className="mono text-[10.5px] text-muted shrink-0">servers {memGb(row.stack_mem)}</span>
                      )}
                      {row.cpu_pct >= 1 && <span className="mono text-[10.5px] text-muted shrink-0">cpu {Math.round(row.cpu_pct)}%</span>}
                      <span className="mono text-muted w-14 text-right shrink-0">{memGb(row.mem)} GB</span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
          <div className="px-3 py-1.5 border-t border-edge text-[10px] mono text-muted shrink-0">
            a chat's number is its agent, its helpers and its task's dev servers · measured by the kernel
          </div>
        </div>
      )}
    </div>
  );
}
