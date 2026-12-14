// A workspace page (Team, Settings, …) opened over a game page: a wide sheet from the right (full screen
// on a phone). The game page stays mounted underneath with its filters, scroll and open player; the
// address carries `?panel=<id>`, so Back and Esc close it and the link opens it again.
import { useEffect, useRef, useState, type ReactElement } from 'react';
import { Drawer } from '@/components/Drawer';
import { PageBoundary } from '@/components/feedback';
import { SheetPage } from '@/components/pageFrame';
import type { WorkspacePage } from './workspacePages';

/** Something drawn over the sheet (a dialog, a menu, a popover) that Esc should close first. */
const LAYER_ABOVE = '.dlg, .pop, .cmdk, .sheet, [data-menu-open]';

export function WorkspaceSheet({ page, onClose }: { page: WorkspacePage | null; onClose: () => void }): ReactElement {
  // Keep the last page drawn while the sheet slides out.
  const [shown, setShown] = useState<WorkspacePage | null>(page);
  useEffect(() => { if (page) setShown(page); }, [page]);
  const returnTo = useRef<HTMLElement | null>(null);
  const close = useRef(onClose);
  close.current = onClose;

  useEffect(() => {
    if (!page) return undefined;
    returnTo.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    // Esc closes the sheet, and only the sheet: the game page underneath (an open player, say) keeps its state.
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || document.querySelector(LAYER_ABOVE)) return;
      event.stopPropagation();
      event.preventDefault();
      close.current();
    };
    window.addEventListener('keydown', onKey, true);
    return () => {
      window.removeEventListener('keydown', onKey, true);
      const back = returnTo.current?.isConnected ? returnTo.current : document.querySelector<HTMLElement>('.acct-btn');
      back?.focus({ preventScroll: true });
    };
  }, [page]);

  const [actions, setActions] = useState<HTMLElement | null>(null);
  return (
    <div className="ws-sheet">
      <Drawer open={!!page} onClose={onClose} title={shown?.label ?? ''} headerExtra={<div className="ws-sheet-actions" ref={setActions} />}>
        {shown ? <SheetPage key={shown.id} actions={actions}><div className="ws-sheet-page"><PageBoundary resetKey={shown.id}><shown.Page /></PageBoundary></div></SheetPage> : null}
      </Drawer>
    </div>
  );
}
