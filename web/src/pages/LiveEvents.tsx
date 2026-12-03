// Live events: what the game is sending right now, newest first, for checking an SDK integration.
// Asks for new events every 2 seconds while the tab is visible and not paused; catches up when the tab
// comes back; says Paused or Offline (with the time of the last answer) rather than going quietly stale.
import { Fragment, useCallback, useEffect, useRef, useState, type ReactElement } from 'react';
import { BACKGROUND_HEADER, request } from '@/api';
import { gameURL } from '@/lib/games';
import { clock, number } from '@/lib/format';
import { copyText, useStored } from '@/lib/store';
import type { Game } from '@/lib/types';
import { Empty, Heading, useNotify } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { HiddenPlayers, PlayerActions } from './live/PlayerActions';
import { KEEP, POLL_MS, buildText, distinctShortIds, mergeLive, paramsText, sender, type LiveEvent, type LivePage } from './live/model';

type Status = 'starting' | 'live' | 'paused' | 'offline';

const NARROW = '(max-width: 640px)';
/** Whether the screen is phone-sized; follows rotation and resizing. */
function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => typeof matchMedia === 'function' && matchMedia(NARROW).matches);
  useEffect(() => {
    if (typeof matchMedia !== 'function') return undefined;
    const query = matchMedia(NARROW);
    const change = () => setNarrow(query.matches);
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);
  return narrow;
}

export function LiveEventsPage({ game }: { game: Game }): ReactElement {
  const { toast } = useNotify();
  const [typed, setTyped] = useState('');
  const [player, setPlayer] = useState('');
  const [hidden, setHidden] = useStored<string[]>(`avn-live-hidden-${game.id}`, []);
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [paused, setPaused] = useState(false);
  const [status, setStatus] = useState<Status>('starting');
  const [checkedAt, setCheckedAt] = useState<number | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const cursor = useRef<number | null>(null);
  const busy = useRef(false);
  // Bumped when the player filter or game changes: an answer to an older question is dropped.
  const generation = useRef(0);

  // A new player filter starts again from the newest events.
  useEffect(() => { const timer = setTimeout(() => setPlayer(typed.trim()), 400); return () => clearTimeout(timer); }, [typed]);
  useEffect(() => { setEvents([]); setOpen(null); setStatus('starting'); }, [player, game.id]);
  useEffect(() => { generation.current += 1; busy.current = false; cursor.current = null; }, [player, hidden, game.id]);

  const poll = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    const asked = generation.current;
    try {
      const query = new URLSearchParams({ limit: String(cursor.current == null ? 50 : 200) });
      if (cursor.current != null) query.set('after', String(cursor.current));
      if (player) query.set('player', player);
      for (const id of hidden) query.append('exclude_player', id);
      // Every answer after the first is the page polling by itself, not the person asking (Usage leaves it out).
      const page = await request<LivePage>(`${gameURL(game)}/events/live?${query}`, cursor.current == null ? {} : { headers: { [BACKGROUND_HEADER]: '1' } });
      if (asked !== generation.current) return;
      cursor.current = page.cursor;
      setEvents((shown) => mergeLive(shown, page.events));
      setCheckedAt(Date.now());
      setStatus('live');
    } catch {
      if (asked === generation.current) setStatus('offline'); // keeps asking: the next tick tries again
    } finally {
      if (asked === generation.current) busy.current = false;
    }
  }, [game, hidden, player]);

  useEffect(() => {
    // Pausing drops an answer still on its way, so nothing new appears after Pause. The cursor is kept,
    // so Resume asks again from where the last shown answer ended.
    if (paused) { generation.current += 1; busy.current = false; setStatus('paused'); return undefined; }
    void poll();
    const timer = setInterval(() => { if (document.visibilityState === 'visible') void poll(); }, POLL_MS);
    const back = () => { if (document.visibilityState === 'visible') void poll(); };
    document.addEventListener('visibilitychange', back);
    return () => { clearInterval(timer); document.removeEventListener('visibilitychange', back); };
  }, [paused, poll]);

  const word = status === 'live' ? 'Listening' : status === 'paused' ? 'Paused' : status === 'offline' ? 'Offline' : 'Connecting…';
  const since = checkedAt ? ` · last answer ${clock(new Date(checkedAt).toISOString())}` : '';
  // A build column only when the events shown come from more than one build (else it says the same on every row).
  const excluded = new Set(hidden);
  const visible = events.filter((item) => !excluded.has(sender(item)));
  const builds = [...new Set(visible.map(buildText))];
  const narrow = useNarrow();
  const manyBuilds = builds.length > 1;
  const players = [...new Set(visible.map(sender))];
  const manyPlayers = players.length > 1;
  const shortIds = distinctShortIds(players);
  // On a phone the player and build are read in the opened row, so the table keeps its width for the parameters.
  const playerColumn = manyPlayers && !narrow;
  const buildColumn = manyBuilds && !narrow;
  const columns = 4 + (playerColumn ? 1 : 0) + (buildColumn ? 1 : 0);
  const copy = async (item: LiveEvent) => { toast((await copyText(JSON.stringify(item, null, 2))) ? 'Event copied as JSON.' : 'Copy failed — your browser blocked clipboard access.'); };

  const onlyPlayer = (id: string) => { setTyped(id); setPlayer(id); };
  const hidePlayer = (id: string) => {
    setHidden((list) => list.includes(id) ? list : [...list, id]);
    if (typed.trim() === id) onlyPlayer('');
  };
  const playerActions = (id: string, full = false) => id === '—' ? <span className="muted">—</span> : <PlayerActions player={id} short={shortIds.get(id)} full={full} onOnly={onlyPlayer} onHide={hidePlayer} />;

  return (
    <>
      <Heading title="Live events" />
      <section className="panel live-panel">
        <div className="panel-header live-head">
          <div className="live-player-filter">
            <div className="search"><Ico name="search" size={16} /><input type="search" aria-label="Only one player" placeholder="Only one player: user or device ID…" value={typed} onChange={(event) => setTyped(event.target.value)} /></div>
            <HiddenPlayers players={hidden} onChange={setHidden} />
            {!player && !manyPlayers && !narrow && players.length > 0 && players[0] !== '—' ? playerActions(players[0]!) : null}
          </div>
          <div className="quiet-actions">
            <span className={`live-state is-${status}`} role="status" title={since ? since.slice(3) : undefined}><span className="live-dot" aria-hidden="true" /><span>{word}{status === 'live' ? null : <span className="live-since">{since}</span>}</span></span>
            <button type="button" className="button" onClick={() => setPaused(!paused)}>{paused ? <><Ico name="play" size={14} /> Resume</> : 'Pause'}</button>
            <button type="button" className="button" disabled={!events.length} onClick={() => setEvents([])}><Ico name="close" size={14} /> Clear</button>
          </div>
        </div>
        {visible.length ? (
          <div className="table-wrap">
            <table className="compact-table live-table">
              <thead><tr><th className="c-time" title="When the game says it happened, in your time. Rows are in the order the server received them, newest first.">Time</th><th className="c-event">Event</th>{playerColumn ? <th className="c-player">Player</th> : null}{buildColumn ? <th className="c-build">Build</th> : null}<th className="c-params">Parameters</th><th className="c-copy"><span className="sr-only">Copy</span></th></tr></thead>
              <tbody>
                {visible.map((item) => (
                  <Fragment key={item.event_id}>
                  <tr className={`click${open === item.event_id ? ' picked' : ''}`} tabIndex={0} aria-expanded={open === item.event_id} onClick={() => setOpen(open === item.event_id ? null : item.event_id)} onKeyDown={(event) => { if (event.key === 'Enter' && event.target === event.currentTarget) setOpen(open === item.event_id ? null : item.event_id); }}>
                    <td className="c-time">{clock(item.client_ts)}</td>
                    <td className="c-event"><b>{item.name}</b></td>
                    {playerColumn ? <td className="c-player">{playerActions(sender(item))}</td> : null}
                    {buildColumn ? <td className="c-build">{buildText(item)}</td> : null}
                    <td className="c-params live-params" title={paramsText(item.params)}>{paramsText(item.params) || <span className="muted">—</span>}</td>
                    <td className="c-copy"><button type="button" className="icon-button" aria-label="Copy as JSON" title="Copy as JSON" onClick={(event) => { event.stopPropagation(); void copy(item); }}><Ico name="copy" size={14} /></button></td>
                  </tr>
                  {open === item.event_id ? (
                    <tr className="live-detail">
                      <td colSpan={columns}>
                        <dl>
                          <dt>Player</dt><dd>{playerColumn ? sender(item) : playerActions(sender(item), true)}</dd>
                          <dt>Build</dt><dd>{buildText(item)}</dd>
                          <dt>Session</dt><dd>{item.session_id ?? '—'}</dd>
                          <dt>Received</dt><dd>{clock(item.server_ts)}</dd>
                        </dl>
                        <pre>{JSON.stringify(item.params, null, 2)}</pre>
                      </td>
                    </tr>
                  ) : null}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty title={status === 'offline' ? 'Can’t reach the server' : events.length ? 'All received events are hidden' : player ? 'Nothing from this ID yet' : 'Waiting for events'}
            action={player && status !== 'offline' ? <button type="button" className="button" onClick={() => setTyped('')}>Show every player</button> : undefined}>
            {status === 'offline' ? 'Still trying every 2 seconds.' : events.length ? 'Show hidden players to see their events.' : player ? 'Check the ID, or open the game on that device.' : 'Open the game on a test device; its events appear here.'}
          </Empty>
        )}
        {visible.length ? <div className="foot-note live-foot">The newest {visible.length === 1 ? 'event' : `${number(Math.min(visible.length, KEEP))} events`}{manyBuilds ? '' : ` · build ${builds[0]}`}</div> : null}
      </section>
    </>
  );
}
