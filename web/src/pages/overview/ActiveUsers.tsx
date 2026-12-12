// Peak day, WAU, MAU and stickiness counted back from the last day of the range, as a row of numbers
// without card chrome. Daily players is a headline number above, so it is not repeated here.
import { Share } from '@/components/Share';
import type { ReactElement, ReactNode } from 'react';
import { number, prettyDay, shortDay, today } from '@/lib/format';
import type { OverviewActive } from '@/lib/types';

/** A row of headline numbers without card chrome. */
export function Stats({ items }: { items: Array<[ReactNode, ReactNode, ReactNode?]> }): ReactElement {
  return <div className="stat-strip">{items.map(([label, value, note], index) => <div key={index} className="stat"><span className="stat-label">{label}</span><strong className="stat-value">{value}</strong>{note ? <span className="stat-note">{note}</span> : null}</div>)}</div>;
}

export function ActiveUsers({ active }: { active: OverviewActive }): ReactElement {
  const tip = (text: string, label: string) => <span title={text}>{label}</span>;
  return (
    <div className="active-users">
      <p className="help more-until">Up to {prettyDay(active.last_day)}{active.last_day === today() ? ', still in progress' : ''}</p>
      <div className="panel-body">
        <Stats items={[
          [tip('The day in the range with the most distinct players', 'Peak DAU'), number(active.peak_dau?.players || 0), active.peak_dau ? shortDay(active.peak_dau.day) : ''],
          [tip('Distinct players in the 7 days up to and including that day', 'WAU'), number(active.wau), '7 days'],
          [tip('Distinct players in the 30 days up to and including that day', 'MAU'), number(active.mau), '30 days'],
          [tip('Average DAU over the last 30 days divided by MAU: how much of the monthly audience plays on a typical day', 'Stickiness'), active.stickiness === null ? '—' : <Share part={Math.round(active.avg_dau_30 ?? 0)} whole={active.mau} percent={active.stickiness} />, 'avg DAU ÷ MAU'],
        ]} />
      </div>
    </div>
  );
}
