// Current game ingest status in the top bar, with recent activity and storage in its popover.
import { useEffect, useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { Popover } from '@avn/ui';
import { useRead } from '@/api';
import { fileSize } from '@/lib/format';
import { gameURL } from '@/lib/games';
import type { Game, IngestMeterData } from '@/lib/types';

const POLL_MS = 30000;
export const QUIET_AFTER_SECONDS = 5 * 60;
export const STALE_AFTER_SECONDS = 30 * 60;

export type MeterState = 'live' | 'quiet' | 'stale' | 'empty';
/** live until 5 minutes without an event, quiet until 30, then stale; empty when nothing was ever received. */
export function meterState(ageSeconds: number | null): MeterState {
  if (ageSeconds == null) return 'empty';
  return ageSeconds < QUIET_AFTER_SECONDS ? 'live' : ageSeconds < STALE_AFTER_SECONDS ? 'quiet' : 'stale';
}
/** "4s ago", "8 min ago", "2 h ago", "3 d ago". */
export function ago(seconds: number): string {
  const value = Math.max(0, Math.round(seconds));
  if (value < 60) return `${value}s ago`;
  if (value < 3600) return `${Math.floor(value / 60)} min ago`;
  if (value < 86400) return `${Math.floor(value / 3600)} h ago`;
  return `${Math.floor(value / 86400)} d ago`;
}
export const STATE_WORD: Record<MeterState, string> = { live: 'Live', quiet: 'Quiet', stale: 'Nothing arriving', empty: 'Nothing arriving' };
const number = (value: number): string => value.toLocaleString();

/** Seconds since the last event, counted from the server's clock at the time of the answer plus the time since. */
function useAge(data: IngestMeterData | undefined, answeredAt: number): number | null {
  const [, tick] = useState(0);
  useEffect(() => { const timer = setInterval(() => tick((count) => count + 1), 5000); return () => clearInterval(timer); }, []);
  if (!data?.last_event_at) return null;
  return (Date.parse(data.now) - Date.parse(data.last_event_at)) / 1000 + Math.max(0, (Date.now() - answeredAt) / 1000);
}

function Bars({ hourly }: { hourly: IngestMeterData['hourly'] }): ReactElement {
  const most = Math.max(1, ...hourly.map((item) => item.events));
  const width = 260 / hourly.length;
  return (
    <svg viewBox="0 0 260 44" className="ingest-bars" preserveAspectRatio="none" role="img" aria-label="Events received in each of the last 24 hours">
      {hourly.map((item, index) => { const height = Math.max(1.5, (item.events / most) * 42); return <rect key={item.hour} x={index * width + 1} y={44 - height} width={width - 2} height={height} rx="1.5" className={index === hourly.length - 1 ? 'now' : undefined}><title>{`${item.hour.slice(11)}:00 · ${number(item.events)} events`}</title></rect>; })}
    </svg>
  );
}

export function IngestMeter({ game }: { game: Game }): ReactElement {
  const query = useRead<IngestMeterData>(`${gameURL(game)}/health/live`, { refetchInterval: POLL_MS, background: true });
  const data = query.data;
  const age = useAge(data, query.dataUpdatedAt);
  const state = meterState(age);
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  if (!data) return <></>;
  const word = STATE_WORD[state];
  return (
    <>
      <button type="button" ref={button} className={`icon-btn ingest-trigger is-${state}`} aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen((value) => !value)} aria-label={`Ingest status: ${word}`} title={`Ingest status: ${word}`}>
        <span className="ingest-dot" aria-hidden="true" />
        {state === 'live' ? <span className="ingest-rate" aria-hidden="true">{number(Math.round(data.per_minute))}/min</span> : null}
      </button>
      {open ? createPortal(
        <Popover position="fixed" className="ingest-pop" anchor={button} width={308} open={open} onClose={() => setOpen(false)}>
          <div className="ingest-details">
            <h3>Ingest <span className={`ingest-state is-${state}`}>{word}</span></h3>
            <div className="ingest-top">
              <div><b>{number(data.events_24h)}</b><span>events in 24 h</span></div>
              <div><b>{number(data.players_now)}</b><span>players in the last {data.recent_minutes} min</span></div>
            </div>
            <Bars hourly={data.hourly} />
            <div className="ingest-axis"><span>24 h ago</span><span>now</span></div>
            <dl>
              <dt>Last event</dt><dd>{age == null ? 'None yet' : ago(age)}</dd>
              <dt>Rate</dt><dd>{data.per_minute} events / min <small>(last {data.recent_minutes} min)</small></dd>
              {data.versions.length ? <><dt>Sending now</dt><dd>{data.versions.map((item) => `${item.version} · ${Math.round((100 * item.events) / Math.max(1, data.versions.reduce((sum, entry) => sum + entry.events, 0)))}%`).join(', ')}</dd></> : null}
              <dt>Stored</dt><dd>{fileSize(data.stored_bytes)}</dd>
            </dl>
          </div>
        </Popover>,
        document.body,
      ) : null}
    </>
  );
}
