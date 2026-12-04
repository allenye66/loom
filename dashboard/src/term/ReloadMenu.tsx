import { useEffect, useRef } from 'react';
import { useMenuAlign } from './useMenuAlign';

export type ReloadAsk = { working: boolean; draft: boolean };

/** The header's ↻: fix a garbled terminal without closing the chat. Two levels —
 *  • redraw: re-measure the pane, re-sync the size with the agent's pty and repaint. Instant; touches nothing — and so it can NOT remove text that was
 *    already printed twice (claude re-prints its last answer on every resize and leaves the old copy behind; the duplicate is in the byte stream a redraw
 *    replays). Fixes a blank, stale or torn screen.
 *  • restart: relaunch the agent (same conversation, `--resume`) at the CURRENT width. An inline renderer hard-wraps what it
 *    prints at the width it had at that moment, so text printed while the pane was narrow stays narrow after widening, and a
 *    browser refresh just replays it; a restart reprints the whole conversation. If the agent is mid-turn or you have unsent
 *    text, the server refuses first and this asks (`ask`) before doing it anyway. */
export function ReloadMenu({
  agent,
  open,
  setOpen,
  ask,
  clearAsk,
  hint,
  onRedraw,
  onRestart,
}: {
  agent: string;
  open: boolean;
  setOpen: (v: boolean) => void;
  ask: ReloadAsk | null;
  clearAsk: () => void;
  /** A resize since this session started probably left a duplicated copy of claude's last answer on screen. */
  hint?: boolean;
  onRedraw: () => void;
  onRestart: (force: boolean) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const align = useMenuAlign(open, box, 320);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) {
        setOpen(false);
        clearAsk();
      }
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setOpen(false);
        clearAsk();
      }
    };
    document.addEventListener('mousedown', away);
    window.addEventListener('keydown', esc);
    return () => {
      document.removeEventListener('mousedown', away);
      window.removeEventListener('keydown', esc);
    };
  }, [open, setOpen, clearAsk]);

  const item = 'w-full text-left rounded-md px-2.5 py-2 hover:bg-surface-2 flex flex-col gap-0.5';
  return (
    <div ref={box} className="relative shrink-0">
      <button
        onClick={() => {
          clearAsk();
          setOpen(!open);
        }}
        title={
          hint
            ? 'resizing made claude print its last answer again, so the screen likely has a duplicate — restart the agent to clean it (the conversation is kept)'
            : 'screen garbled after a resize? redraw it, or restart the agent (keeps the conversation)'
        }
        className={`relative text-[13px] leading-none mono border rounded px-1.5 py-0.5 ${
          open ? 'border-accent-dim text-accent bg-accent/10' : hint ? 'border-accent-dim text-accent' : 'border-edge text-muted hover:text-ink'
        }`}
      >
        ↻
        {hint && <span className="absolute -top-1 -right-1 w-1.5 h-1.5 rounded-full bg-accent" />}
      </button>
      {open && (
        <div className={`absolute ${align === 'right' ? 'right-0' : 'left-0'} top-full mt-1.5 w-80 max-w-[92vw] z-50 rounded-lg border border-edge bg-surface shadow-2xl p-1.5 flex flex-col gap-0.5`}>
          <button
            className={item}
            onClick={() => {
              onRedraw();
              setOpen(false);
            }}
          >
            <span className="text-[12px] text-ink">redraw screen</span>
            <span className="text-[11px] text-muted leading-snug">
              Re-measures the pane and repaints. Instant, changes nothing — fixes a blank or torn screen. It can’t remove text that’s already on screen twice.
            </span>
          </button>
          {!ask ? (
            <button className={item} onClick={() => onRestart(false)}>
              <span className="text-[12px] text-ink">restart {agent}</span>
              <span className="text-[11px] text-muted leading-snug">
                Relaunches it at the current width so the whole conversation is re-printed cleanly — removes duplicated or mis-wrapped text left by a resize. The
                conversation is kept.{hint ? ' This is the one to use now.' : ''}
              </span>
            </button>
          ) : (
            <div className="rounded-md border border-warn/40 bg-warn/10 px-2.5 py-2 flex flex-col gap-1.5">
              <div className="text-[11px] text-ink leading-snug">
                {ask.working && <div>{agent} is mid-turn — restarting interrupts it (you’d need to ask it to continue).</div>}
                {ask.draft && <div>You have unsent text in the input box — restarting drops it.</div>}
              </div>
              <div className="flex gap-1.5">
                <button onClick={() => onRestart(true)} className="text-[11px] px-2 py-1 rounded bg-warn/20 text-warn border border-warn/40 hover:bg-warn/30">
                  restart anyway
                </button>
                <button onClick={clearAsk} className="text-[11px] px-2 py-1 rounded border border-edge text-muted hover:text-ink">
                  cancel
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
