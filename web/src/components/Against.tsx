// "Up 12%": a headline number's change on the period before, in words so colour never says it alone.
import type { ReactElement } from 'react';
import type { Change } from '@/pages/overview/headline';

// With nothing to compare it says nothing: the page says that once, not under every number.
export function Against({ change, unit, after }: { change: Change | null; unit: '%' | ' pts'; after?: boolean }): ReactElement | null {
  if (!change) return null;
  return (
    <>
      {after ? ' · ' : null}
      {change.direction === 'same'
        ? <span>Same as before</span>
        : <span className={`d ${change.direction}`}>{change.direction === 'up' ? 'Up' : 'Down'} {change.amount}{unit}</span>}
    </>
  );
}
