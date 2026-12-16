// Who's playing, by one dimension: value, share bar, players, share. A click on a value filters to it.
import type { ReactElement, ReactNode } from 'react';
import { dimensionText, languageName, number, percent } from '@/lib/format';
import { DIMENSION_LABELS, type Dimension } from '@/lib/filters';
import type { OverviewBreakdownRow, OverviewLanguageRow } from '@/lib/types';
import { breakdownShares } from './maths';

function ShareTable({ label, rows, total, chosen = [], name }: { label: string; rows: OverviewLanguageRow[]; total: number; chosen?: string[]; name: (value: string, picked: boolean) => ReactNode }): ReactElement {
  return (
    <table className="breakdown">
      <thead><tr><th>{label}</th><th><span className="sr-only">Share bar</span></th><th className="num">Players</th><th className="num">Share</th></tr></thead>
      <tbody>
        {breakdownShares(rows, total).map((row) => {
          const picked = chosen.includes(row.value);
          return (
            <tr key={row.value} className={picked ? 'chosen' : ''}>
              <td>{name(row.value, picked)}</td>
              <td className="breakdown-bar"><span style={{ width: `${row.width}%` }} /></td>
              <td className="num">{number(row.players)}</td>
              <td className="num muted">{row.share === null ? '—' : percent(row.share)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

export function BreakdownTable({ dimension, rows, total, chosen, onToggle }: { dimension: Dimension; rows: OverviewBreakdownRow[]; total: number; chosen: string[]; onToggle: (dimension: Dimension, value: string) => void }): ReactElement {
  if (!rows.length) return <p className="help panel-body">No data.</p>;
  return <ShareTable label={DIMENSION_LABELS[dimension]} rows={rows} total={total} chosen={chosen}
    name={(value, picked) => <button type="button" className="link-button" title={picked ? 'Remove this filter' : 'Show only this'} onClick={() => onToggle(dimension, value)}>{dimensionText(dimension, value)}</button>} />;
}

/** The device's language. It is not a dashboard filter, so its rows are not buttons. */
export function LanguageTable({ rows, total }: { rows: OverviewLanguageRow[]; total: number }): ReactElement {
  if (!rows.some((row) => row.value !== 'unknown')) return <p className="help panel-body">{rows.length ? 'No build in this range sends the device language yet. It arrives with the next AVN Analytics SDK update.' : 'No data.'}</p>;
  return <ShareTable label="Device language" rows={rows} total={total} name={languageName} />;
}
