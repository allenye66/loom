import type { ReactNode } from 'react';

/** Render `text` with every (case-insensitive) occurrence of `q` wrapped in a highlight. */
export function Highlighted({ text, q }: { text: string; q: string }) {
  if (!q) return <>{text}</>;
  const lower = text.toLowerCase();
  const ql = q.toLowerCase();
  const nodes: ReactNode[] = [];
  let i = 0;
  let key = 0;
  for (let idx = lower.indexOf(ql); idx !== -1; idx = lower.indexOf(ql, i)) {
    if (idx > i) nodes.push(text.slice(i, idx));
    nodes.push(
      <mark key={key++} className="bg-warn/30 text-ink rounded-[2px]">
        {text.slice(idx, idx + q.length)}
      </mark>,
    );
    i = idx + q.length;
  }
  if (i < text.length) nodes.push(text.slice(i));
  return <>{nodes}</>;
}
