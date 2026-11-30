import { artifactHref, ago, bytes, copyArtifact, kindOf, SOURCE_LABEL, useArtifactActions, type Artifact } from './artifactsApi';

const OPENABLE = /\.(html?|pdf|pptx|key|docx?|xlsx|csv|png|jpe?g|gif|webp|svg|md|txt|json)$/i;

/** One logged artifact: what it is, where it came from, and the few things you do with it — open it (a URL as-is; a file from loom's sandboxed
 *  stored copy), reveal the original, copy its link/path, remove it from the log. `showChat` adds the chat that made it (the cross-chat finder). */
export function ArtifactRow({
  a,
  showChat = false,
  onGoChat,
}: {
  a: Artifact;
  showChat?: boolean;
  onGoChat?: (a: Artifact) => void;
}) {
  const { remove, openLocal } = useArtifactActions(a.chat_id);
  const href = artifactHref(a);
  const k = kindOf(a.kind);
  const original = a.ref_type === 'file' && !a.missing;
  const title = a.title || a.ref.split('/').filter(Boolean).pop() || a.ref;
  return (
    <div className="px-3 py-2.5 border-b border-edge last:border-b-0 group">
      <div className="flex items-start gap-2">
        <span className={`text-[10px] mono w-[4.25rem] text-center py-0.5 rounded border shrink-0 mt-0.5 ${k.tone}`}>{k.label}</span>
        <div className="min-w-0 flex-1">
          {href ? (
            <a
              href={href}
              target="_blank"
              rel="noreferrer"
              title={a.ref_type === 'file' ? `${a.ref} — opens loom's stored copy in a sandboxed tab` : a.ref}
              className="text-[12.5px] text-ink font-medium hover:text-accent break-words leading-snug"
            >
              {title}
            </a>
          ) : (
            <span className="text-[12.5px] text-ink font-medium break-words leading-snug" title={a.ref}>
              {title}
            </span>
          )}
          {a.description && <div className="text-[11px] text-muted leading-snug mt-0.5 break-words line-clamp-3">{a.description}</div>}
          <div className="text-[10px] mono text-muted/80 mt-1 flex flex-wrap gap-x-2 gap-y-0.5">
            <span>{ago(a.created)}</span>
            {a.ref_type === 'file' && a.size > 0 && <span>{bytes(a.size)}</span>}
            <span title={SOURCE_LABEL[a.source]}>{a.source === 'tool' || a.source === 'haiku' ? 'auto' : a.source === 'agent' ? 'by agent' : 'by you'}</span>
            {a.ref_type === 'file' && a.missing && <span className="text-bad">file gone, no copy</span>}
            {a.ref_type === 'file' && !a.missing && !a.has_copy && <span className="text-warn">not copied (too big)</span>}
            {a.ref_type === 'file' && a.has_copy && !original && <span className="text-warn">original deleted — copy kept</span>}
          </div>
          {showChat && (
            <div className="text-[10px] mono text-muted mt-1 flex items-center gap-1.5 min-w-0">
              <span className="shrink-0">from</span>
              <span className="text-ink/80 truncate">{a.chat_name}</span>
              {a.archived && <span className="shrink-0 px-1 rounded border border-edge">archived</span>}
              {a.repo && <span className="shrink-0">· {a.repo}</span>}
            </div>
          )}
        </div>
      </div>
      <div className="mt-1.5 pl-[4.75rem] flex items-center gap-1.5 flex-wrap">
        {href && (
          <a href={href} target="_blank" rel="noreferrer" className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-accent hover:bg-accent/10">
            open ↗
          </a>
        )}
        {showChat && onGoChat && a.chat_known !== false && (
          <button onClick={() => onGoChat(a)} title="jump to the chat that made it (an archived chat is resumed)" className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink">
            go to chat →
          </button>
        )}
        {original && OPENABLE.test(a.ref) && (
          <button onClick={() => void openLocal(a)} title="open the original file with your default app" className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink">
            open original
          </button>
        )}
        {original && (
          <button onClick={() => void openLocal(a, true)} title="show the original in Finder" className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink">
            reveal
          </button>
        )}
        <button onClick={() => copyArtifact(a)} title={a.ref} className="text-[10px] mono px-1.5 py-0.5 rounded border border-edge text-muted hover:text-ink">
          copy {a.ref_type === 'url' ? 'link' : 'path'}
        </button>
        <div className="flex-1" />
        <button
          onClick={() => remove.mutate(a.id)}
          title="remove from the log (the file itself isn't touched; loom's copy is deleted and it won't be re-detected)"
          className="text-[10px] mono px-1.5 py-0.5 rounded text-muted/60 hover:text-bad opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity"
        >
          remove
        </button>
      </div>
    </div>
  );
}
