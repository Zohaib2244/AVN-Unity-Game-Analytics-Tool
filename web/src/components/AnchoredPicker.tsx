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
    <div ref={host} className="anchored-picker" style={{ '--picker-anchor-height': `${height}px` } as CSSProperties}>
      <Popover anchor={anchor} open={open} onClose={onClose} position="fixed" width={width} className={`bounded-picker ${className ?? ''}${above ? ' above' : ''}`}>
        {children}
      </Popover>
    </div>
  );
}
