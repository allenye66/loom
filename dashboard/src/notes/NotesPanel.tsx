import { useEffect, useRef, useState } from 'react';
import { openNotesModal, resolveNoteConflict, setNote, useNote, useNoteConflict, type NoteMeta } from './notesStore';

function rel(ms: number): string {
  const s = (Date.now() - ms) / 1000;
  if (s < 5) return 'saved just now';
  if (s < 60) return `saved ${Math.floor(s)}s ago`;
  if (s < 3600) return `saved ${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `saved ${Math.floor(s / 3600)}h ago`;
  if (s < 86400 * 30) return `saved ${Math.floor(s / 86400)}d ago`;
  return `saved ${new Date(ms).toLocaleDateString()}`;
}

/** Collapsible per-chat notes drawer, docked to the right of the terminal (below the status
 *  panel when both are open — the parent owns the column). Free text, saved to loom (SQLite — the
 *  agent can read and add to it with `loom notes`) shortly after you stop typing. Seeded from the
 *  stored note, and follows it when it changes underneath you (an agent appended a line) unless you
 *  are typing — in which case a refused save becomes an explicit choice, never a silent overwrite. */
export function NotesPanel({
  chatId,
  meta,
  onClose,
  className = '',
}: {
  chatId: string;
  meta: NoteMeta;
  onClose: () => void;
  className?: string;
}) {
  const note = useNote(chatId);
  const conflict = useNoteConflict(chatId);
  const [text, setText] = useState(note?.text ?? '');
  const lastEdit = useRef(0);
  // The stored note changed under us (an agent added to it, another tab): show it — unless you're mid-sentence.
  useEffect(() => {
    if (conflict || Date.now() - lastEdit.current < 3000) return;
    const stored = note?.text ?? '';
    if (stored !== text) setText(stored);
  }, [note?.text, note?.updated, conflict]);
  // Keep the latest chat metadata without re-seeding text; captured into each save.
  const metaRef = useRef(meta);
  metaRef.current = meta;

  const change = (v: string) => {
    lastEdit.current = Date.now();
    setText(v);
    setNote(chatId, v, metaRef.current);
  };

  return (
    <div className={`min-h-0 bg-surface flex flex-col ${className}`}>
      <div className="px-3 py-2 flex items-center gap-2 border-b border-edge shrink-0">
        <span className="text-[11px] mono text-accent shrink-0">✎ notes</span>
        <span className="text-[10px] mono text-muted truncate flex-1">
          {note?.updated ? rel(note.updated) : 'not saved yet'}
          {note?.updatedBy && note.updatedBy !== 'user' ? ' · edited by the agent' : ''}
        </span>
        <button
          onClick={openNotesModal}
          title="see all chat notes"
          className="text-[10px] mono text-muted hover:text-accent border border-edge rounded px-1.5 py-0.5 shrink-0"
        >
          all ↗
        </button>
        <button onClick={onClose} title="close notes" className="text-muted hover:text-ink text-sm leading-none px-1 shrink-0">
          ✕
        </button>
      </div>
      {conflict && (
        <div className="px-3 py-2 border-b border-warn/40 bg-warn/10 text-[11px] text-ink space-y-1.5" data-testid="note-conflict">
          <div>
            This note changed while you were typing{conflict.updatedBy && conflict.updatedBy !== 'user' ? ' — the agent edited it' : ' — another tab edited it'}. Your text was not saved.
          </div>
          <div className="flex items-center gap-1.5">
            <button
              onClick={() => { resolveNoteConflict(chatId, 'theirs'); setText(conflict.text); }}
              className="px-2 py-0.5 rounded border border-edge hover:border-accent/60"
              title="drop what you typed and show the stored version"
            >
              use their version
            </button>
            <button onClick={() => resolveNoteConflict(chatId, 'mine')} className="px-2 py-0.5 rounded border border-edge hover:border-warn/60" title="replace the stored version with yours">
              keep mine
            </button>
          </div>
        </div>
      )}
      <textarea
        autoFocus
        value={text}
        onChange={(e) => change(e.target.value)}
        placeholder="notes for this chat… (saved in loom — your agent can read and add to them)"
        className="flex-1 min-h-0 resize-none bg-canvas text-ink text-[13px] leading-relaxed px-3 py-2.5 outline-none thin-scroll placeholder:text-muted/50"
      />
      <div className="px-3 py-1.5 border-t border-edge text-[10px] mono text-muted flex items-center justify-between shrink-0">
        <span>saved in loom · `loom notes` for the agent</span>
        <span>{text.length} chars</span>
      </div>
    </div>
  );
}
