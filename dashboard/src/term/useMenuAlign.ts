import { useLayoutEffect, useState, type RefObject } from 'react';

/** Which edge a header popover should hang from. The header wraps at narrow widths, so a button can end up mid-pane; a popover anchored to its RIGHT edge
 *  would then run off the LEFT of the screen. On open, anchor right if there's room for the menu to the left of the button's right edge, else anchor left. */
export function useMenuAlign(open: boolean, ref: RefObject<HTMLElement | null>, menuPx: number): 'right' | 'left' {
  const [align, setAlign] = useState<'right' | 'left'>('right');
  useLayoutEffect(() => {
    if (!open || !ref.current) return;
    const r = ref.current.getBoundingClientRect();
    const need = Math.min(menuPx, window.innerWidth * 0.92);
    setAlign(r.right >= need + 8 || r.left + need > window.innerWidth ? 'right' : 'left');
  }, [open, ref, menuPx]);
  return align;
}
