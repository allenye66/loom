import { useQueryClient } from '@tanstack/react-query';
import { toast } from '../ui/toast';
import { memAction, type ActionResult } from './memoryApi';

export type MemAction = 'keep' | 'unkeep' | 'archive' | 'delete' | 'index';
const PAST: Record<MemAction, string> = { keep: 'kept', unkeep: 'un-kept', archive: 'archived', delete: 'deleted', index: 'added to the index' };

/** Run an action on memory files and tell the user what happened. Archive / delete are reversible (loom's trash), so the toast carries an `undo` that restores
 *  every file it just moved — with the index lines they had. */
export function useMemoryActions() {
  const qc = useQueryClient();
  const refresh = () => void qc.invalidateQueries({ queryKey: ['memory'] });
  const run = async (action: MemAction, paths: string[]): Promise<ActionResult[]> => {
    if (!paths.length) return [];
    let results: ActionResult[];
    try {
      results = await memAction(action, paths);
    } catch (e) {
      toast(e instanceof Error ? e.message : String(e), { kind: 'err' });
      return [];
    }
    const ok = results.filter((r) => r.ok);
    const bad = results.filter((r) => !r.ok);
    if (bad.length) toast(`${bad.length} not ${PAST[action]}: ${bad[0].error}`, { kind: 'err' });
    if (ok.length) {
      const trash = ok.map((r) => r.trash_id).filter((t): t is string => !!t);
      toast(`${ok.length} ${PAST[action]}`, {
        kind: 'ok',
        ttl: trash.length ? 12_000 : undefined,
        action: trash.length
          ? {
              label: 'undo',
              run: async () => {
                for (const t of trash) await memAction('restore', [], t).catch((e) => toast(e instanceof Error ? e.message : String(e), { kind: 'err' }));
                toast('restored', { kind: 'ok' });
                refresh();
              },
            }
          : undefined,
      });
    }
    refresh();
    return results;
  };
  return { run, refresh };
}
