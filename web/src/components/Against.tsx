// "Up 12%": a headline number's change on the period before, in words so colour never says it alone.
import type { ReactElement } from 'react';
import type { Change } from '@/pages/overview/headline';

export function Against({ change, unit }: { change: Change | null; unit: '%' | ' pts' }): ReactElement {
  if (!change) return <span className="muted">Nothing earlier to compare</span>;
  if (change.direction === 'same') return <span>Same as before</span>;
  return <span className={`d ${change.direction}`}>{change.direction === 'up' ? 'Up' : 'Down'} {change.amount}{unit}</span>;
}
