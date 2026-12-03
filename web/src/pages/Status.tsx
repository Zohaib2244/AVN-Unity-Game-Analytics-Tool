// Server status (avn-ux "server status" pattern): the machine, its live/quiet state, the key numbers,
// then event arrivals per day for one game (remembered in ?game=, as before).
import { useCallback, useEffect, useRef, useState, type CSSProperties, type MouseEvent, type ReactElement } from 'react';
import { useNavigate, useSearch } from '@tanstack/react-router';
import { refreshAll } from '@/api';
import { useSession } from '@/app/session';
import { STATE_WORD, ago } from '@/app/IngestMeter';
import { freshest, useLive } from '@/app/live';
import { number, platformLabel, plural } from '@/lib/format';
import type { Game } from '@/lib/types';
import { Activity } from '@/components/Activity';
import { Empty, Heading, LoadError, Metric } from '@/components/feedback';
import { MiniPC } from '@/components/flavour';
import { Ico } from '@/components/icons';
import { Heartbeat, Popover, RememberedDetails, SingleSelect, Tag } from '@avn/ui';
import { Databases } from './status/Databases';
import { useDatabaseHealth, warningCount } from './status/model';

/** One link on top when a database needs a look; what is wrong is said once, in Databases further down. */
function WarningSummary(): ReactElement | null {
  const query = useDatabaseHealth(true);
  const count = warningCount(query.data?.warnings ?? []);
  if (!count) return null;
  const show = (event: MouseEvent) => {
    event.preventDefault();
    document.getElementById('databases')?.scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
  };
  return (
    <p className="status-warning-line" role="status">
      <a href="#databases" onClick={show}><Tag kind="warn">{plural(count, 'database warning')}</Tag><Ico name="arrow" size={12} /></a>
    </p>
  );
}

function ArrivalGamePicker({ games, game, onChange }: { games: Game[]; game: Game; onChange: (id: string) => void }): ReactElement {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [placement, setPlacement] = useState({ above: false, height: 0 });
  const anchor = useRef<HTMLButtonElement>(null);
  const searchBox = useRef<HTMLInputElement>(null);
  const options = games.map((item) => ({
    value: item.id,
    label: `${item.name} · ${platformLabel(item.platform)}${item.archived_at ? ' · archived' : ''}`,
    // Under a platform heading the platform is already said once.
    short: `${item.name}${item.archived_at ? ' · archived' : ''}`,
    platform: item.platform,
  }));
  const visible = options.filter(({ label }) => label.toLowerCase().includes(search.trim().toLowerCase()));
  const current = options.find((item) => item.value === game.id)?.label;
  const dismiss = useCallback(() => {
    setOpen(false);
    setSearch('');
  }, []);
  const place = useCallback(() => {
    const bounds = anchor.current?.getBoundingClientRect();
    if (!bounds) return;
    const below = innerHeight - bounds.bottom;
    setPlacement({ above: below < 280 && bounds.top - 52 > below, height: bounds.height });
  }, []);
  useEffect(() => {
    if (!open) return;
    searchBox.current?.focus({ preventScroll: true });
    const onScroll = (event: Event) => {
      if (event.target instanceof Element && event.target.closest('.arrival-game-pop')) return;
      const bounds = anchor.current?.getBoundingClientRect();
      if (!bounds || bounds.bottom <= 52 || bounds.top >= innerHeight - 60) dismiss();
      else place();
    };
    window.addEventListener('resize', place);
    document.addEventListener('scroll', onScroll, true);
    return () => {
      window.removeEventListener('resize', place);
      document.removeEventListener('scroll', onScroll, true);
    };
  }, [open, place, dismiss]);
  const pick = (id: string) => {
    dismiss();
    anchor.current?.focus({ preventScroll: true });
    onChange(id);
  };
  const list = (items: typeof options) => <SingleSelect key={search} options={items} value={game.id} onChange={pick} />;
  return (
    <div className="arrival-game" style={{ '--arrival-trigger-height': `${placement.height}px` } as CSSProperties}>
      <button ref={anchor} type="button" className="select" title={current} aria-haspopup="dialog" aria-expanded={open}
        onKeyDown={(event) => { if (open && event.key === 'Escape') dismiss(); }}
        onClick={() => { if (open) dismiss(); else { place(); setOpen(true); } }}>
        <span>{current}</span><Ico name="chevron" size={12} />
      </button>
      <Popover position="fixed" open={open} onClose={dismiss} anchor={anchor} width={300} className={`arrival-game-pop${placement.above ? ' opens-above' : ''}`}>
        {options.length > 7 ? <input ref={searchBox} type="search" aria-label="Search arrival games" placeholder="Search games…" value={search}
          onKeyDown={(event) => { if (event.key === 'Escape') anchor.current?.focus({ preventScroll: true }); }}
          onChange={(event) => setSearch(event.target.value)} /> : null}
        {!visible.length ? <p className="muted">No matching games.</p> : options.length <= 12 || search.trim() ? list(visible) : (
          <div className="arrival-game-groups">
            {[...new Set(visible.map((item) => item.platform))].map((platform) => (
              <RememberedDetails key={platform} storageKey="avn-arrival-platforms" name={platform} summary={platformLabel(platform)} defaultOpen>
                {list(visible.filter((item) => item.platform === platform).map((item) => ({ ...item, label: item.short })))}
              </RememberedDetails>
            ))}
          </div>
        )}
      </Popover>
    </div>
  );
}

export function StatusPage(): ReactElement {
  const { me, overview, overviewError, retryOverview } = useSession();
  const totalsReady = overview.totals_ready !== false;
  const navigate = useNavigate();
  const search = useSearch({ strict: false }) as Record<string, string | undefined>;
  const game = overview.games.find((item) => item.id === search.game) || overview.games[0];
  // The same words and the same read as the sidebar chip and the game cards, asked again every 30 seconds.
  const top = freshest([...useLive(overview.games).values()]);
  const live = top?.state === 'live';
  return (
    <>
      <Heading title="Server status" actions={<button type="button" className="button" onClick={() => void refreshAll()}><Ico name="refresh" size={14} /> Refresh</button>} />
      {overviewError ? <LoadError error={overviewError} onRetry={retryOverview} /> : null}
      {me.is_admin ? <WarningSummary /> : null}
      <section className="panel">
        <div className="srv-top">
          <MiniPC />
          <div className="srv-state">
            <span className="row-wrap"><Heartbeat live={live} tick={top?.data?.last_event_at ?? undefined} count={overview.today ?? 0} label={top ? STATE_WORD[top.state] : 'Loading…'} /></span>
            <span className="muted">{top?.age != null ? `Last event ${ago(top.age)}` : top ? 'No events yet' : 'Checking…'}</span>
          </div>
        </div>
      </section>
      <div className="kpis">
        <Metric label="Registered games" value={number(overview.games.length)} note="Platform versions counted separately" />
        <Metric label="Events collected" value={totalsReady ? number(overview.events) : '—'} note="Safely stored, never double-counted" />
        <Metric label="Events today" value={totalsReady ? number(overview.today) : '—'} note={totalsReady ? `${number(overview.anonymous_today)} without a player ID · local time` : overviewError ? 'Totals unavailable' : 'Loading totals…'} />
        <Metric label="Players today" value={totalsReady ? number(overview.dau_today) : '—'} note="Unique player IDs · local time" />
      </div>
      <section className="panel">
        <div className="panel-header"><div><h2 title="Received by the server · choose any days · UTC">Event arrivals</h2></div></div>
        <div className="panel-body">
          {game ? (
            <>
              <div className="toolbar"><ArrivalGamePicker games={overview.games} game={game} onChange={(id) => void navigate({ to: '/status', search: { game: id }, resetScroll: false })} /></div>
              <div id="arrivals"><Activity key={game.id} game={game} /></div>
            </>
          ) : <Empty title="No arrivals yet">Register a game and daily counts will appear here.</Empty>}
        </div>
      </section>
      {me.is_admin ? <Databases highlight={search.warning?.split(',').filter(Boolean)} /> : null}
    </>
  );
}
