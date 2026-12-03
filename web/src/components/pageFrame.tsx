// Where a workspace page is drawn: as its own route (/team, /usage, …) or in the sheet that opens over a
// game page. In the sheet the sheet's header carries the title, and the page's own search (Usage's range,
// Server status's game) is kept in the sheet, so the game page's address keeps only `panel`.
import { createContext, useCallback, useContext, useState, type ReactElement, type ReactNode } from 'react';
import { useNavigate, useSearch } from '@tanstack/react-router';

export type PageSearch = Record<string, string | undefined>;
type Frame = { search: PageSearch; setSearch: (next: PageSearch) => void; actions: HTMLElement | null };
const SheetFrame = createContext<Frame | null>(null);

/**
 * Draws a page inside the workspace sheet: its search lives in the sheet, not in the address, and its
 * heading actions go to `actions`, a place in the sheet's header beside the title.
 */
export function SheetPage({ actions, children }: { actions: HTMLElement | null; children: ReactNode }): ReactElement {
  const [search, setSearch] = useState<PageSearch>({});
  return <SheetFrame.Provider value={{ search, setSearch, actions }}>{children}</SheetFrame.Provider>;
}

/** Inside the workspace sheet: where the page's heading actions go (null until the header is drawn). */
export function useSheet(): { actions: HTMLElement | null } | null {
  const frame = useContext(SheetFrame);
  return frame ? { actions: frame.actions } : null;
}

/** The page's own search parameters and a way to change them, from the address or from the sheet. */
export function usePageSearch(path: string): [PageSearch, (next: PageSearch) => void] {
  const frame = useContext(SheetFrame);
  const routed = useSearch({ strict: false }) as PageSearch;
  const navigate = useNavigate();
  const setRouted = useCallback((next: PageSearch) => { void navigate({ to: path, search: next as Record<string, string>, resetScroll: false }); }, [navigate, path]);
  return frame ? [frame.search, frame.setSearch] : [routed, setRouted];
}
