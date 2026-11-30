import { useState } from 'react';
import { ArtifactRow } from './ArtifactRow';
import { useArtifactActions, useChatArtifacts } from './artifactsApi';
import { openArtifactsModal } from './artifactsStore';
import { toast } from '../ui/toast';

/** Per-chat artifacts drawer (docked with status and notes): everything this chat produced — published claude.ai artifacts and docs, HTML
 *  reports, decks, PDFs, preview URLs — newest first. The agent logs the ones that matter (`loom artifact add`); loom also finds published
 *  Artifacts and report-like files in the transcript on its own. Open ones from here without searching the conversation. */
export function ArtifactsPanel({ chatId, onClose, className = '' }: { chatId: string; onClose: () => void; className?: string }) {
  const { data, isLoading } = useChatArtifacts(chatId, true);
  const { add } = useArtifactActions(chatId);
  const [adding, setAdding] = useState(false);
  const [ref, setRef] = useState('');
  const [title, setTitle] = useState('');
  const items = data ?? [];

  const submit = () => {
    if (!ref.trim() || add.isPending) return;
    add.mutate(
      { ref: ref.trim(), title: title.trim() || undefined },
      {
        onSuccess: () => {
          setRef('');
          setTitle('');
          setAdding(false);
        },
        onError: (e) => toast(e instanceof Error ? e.message : 'couldn’t add it', { kind: 'err' }),
      },
    );
  };

  return (
    <div className={`min-h-0 bg-surface flex flex-col ${className}`}>
      <div className="px-3 py-2 flex items-center gap-2 border-b border-edge shrink-0">
        <span className="text-[11px] mono text-accent shrink-0">▦ artifacts</span>
        <span className="text-[10px] mono truncate flex-1 text-muted">{items.length ? `${items.length} from this chat` : ''}</span>
        <button
          onClick={() => setAdding((v) => !v)}
          title="log one yourself: paste a URL or a file path"
          className={`text-[10px] mono border rounded px-1.5 py-0.5 shrink-0 ${adding ? 'border-accent-dim text-accent bg-accent/10' : 'border-edge text-muted hover:text-accent'}`}
        >
          + add
        </button>
        <button onClick={openArtifactsModal} title="search artifacts across all your chats" className="text-[10px] mono text-muted hover:text-accent border border-edge rounded px-1.5 py-0.5 shrink-0">
          all ⌕
        </button>
        <button onClick={onClose} title="close artifacts" className="text-muted hover:text-ink text-sm leading-none px-1 shrink-0">
          ✕
        </button>
      </div>
      {adding && (
        <div className="px-3 py-2 border-b border-edge flex flex-col gap-1.5 shrink-0">
          <input
            autoFocus
            value={ref}
            onChange={(e) => setRef(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && submit()}
            placeholder="https://… or /path/to/report.html"
            className="mono text-[11px] px-2 py-1.5 rounded bg-canvas border border-edge outline-none focus:border-accent"
          />
          <div className="flex gap-1.5">
            <input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && submit()}
              placeholder="a name you'll recognise (optional)"
              className="flex-1 min-w-0 text-[11px] px-2 py-1.5 rounded bg-canvas border border-edge outline-none focus:border-accent"
            />
            <button onClick={submit} disabled={!ref.trim() || add.isPending} className="text-[11px] px-2.5 py-1 rounded bg-accent/15 text-accent border border-accent-dim disabled:opacity-40">
              {add.isPending ? '…' : 'log it'}
            </button>
          </div>
        </div>
      )}
      <div className="flex-1 min-h-0 overflow-auto thin-scroll">
        {items.map((a) => (
          <ArtifactRow key={a.id} a={a} />
        ))}
        {!items.length && (
          <div className="px-4 py-6 text-center text-[11px] text-muted leading-relaxed">
            {isLoading ? (
              'looking…'
            ) : (
              <>
                Nothing logged for this chat yet.
                <br />
                Published Artifacts and report files are picked up automatically; agents can also run <span className="mono">loom artifact add</span>. Or paste one with “+ add”.
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
