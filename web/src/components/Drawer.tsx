// @avn/ui's side panel, with one fix every panel needs. The library focuses the panel's first button (the
// close cross) again whenever `onClose` is a new function, which a caller's inline arrow is on every
// redraw: after one typed letter the cursor left the field. Escape and the cross get one steady function.
import { useCallback, useRef, type ComponentProps, type ReactElement } from 'react';
import { Drawer as LibraryDrawer } from '@avn/ui';

export function Drawer({ onClose, ...props }: ComponentProps<typeof LibraryDrawer>): ReactElement {
  const latest = useRef(onClose);
  latest.current = onClose;
  const close = useCallback(() => latest.current(), []);
  return <LibraryDrawer {...props} onClose={close} />;
}
