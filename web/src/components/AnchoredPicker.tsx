import { useLayoutEffect, useRef, useState, type CSSProperties, type ReactElement } from 'react';
import { Popover } from '@avn/ui';

/** A long chooser uses the room above its trigger when there is more space there. */
export function AnchoredPicker({ anchor, open, onClose, width, className, children }: React.ComponentProps<typeof Popover>): ReactElement {
  const host = useRef<HTMLDivElement>(null);
  const [above, setAbove] = useState(false);
  const [height, setHeight] = useState(0);
  useLayoutEffect(() => {
    if (!open) return;
    const place = (event?: Event) => {
      if (event?.target instanceof Node && host.current?.contains(event.target)) return;
      const trigger = anchor.current;
      if (!trigger) return;
      const box = trigger.getBoundingClientRect();
      const frame = trigger.closest('.pop-scroll, main.content')?.getBoundingClientRect();
      const middle = box.top + box.height / 2;
      if (event && (middle < Math.max(frame?.top ?? 0, 0) || middle > Math.min(frame?.bottom ?? Infinity, window.innerHeight))) {
        onClose();
        return;
      }
      setAbove(box.top > window.innerHeight - box.bottom);
      setHeight(box.height);
    };
    place();
    document.addEventListener('scroll', place, true);
    window.addEventListener('resize', place);
    return () => { document.removeEventListener('scroll', place, true); window.removeEventListener('resize', place); };
  }, [anchor, open, onClose]);

  return (
    // Keys pressed in an open list are the list's: Enter must not save the form around it, and Escape closes
    // only the list (`data-menu-open` is how a pop-up knows to stay).
    <div ref={host} className="anchored-picker" data-menu-open={open || undefined} style={{ '--picker-anchor-height': `${height}px` } as CSSProperties}
      onKeyDown={(event) => {
        if (!open) return;
        if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault();
        if (event.key === 'Escape') { event.stopPropagation(); onClose(); anchor.current?.focus({ preventScroll: true }); }
      }}>
      <Popover anchor={anchor} open={open} onClose={onClose} position="fixed" width={width} className={`bounded-picker ${className ?? ''}${above ? ' above' : ''}`}>
        {children}
      </Popover>
    </div>
  );
}
