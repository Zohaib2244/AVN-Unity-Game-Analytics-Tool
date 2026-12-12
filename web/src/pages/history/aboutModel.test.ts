import { expect, it } from 'vitest';
import { chipsFromSearch, eventLinkScope } from '../players/chips';
import { eventPlayerSearch, searchEvents, type AboutEvent } from './aboutModel';
import { historyTab } from './model';

const event: AboutEvent = {
  name: 'LEVEL_ANALYSIS', description: 'A player starts or finishes a level', documented: true, hidden: false,
  count: 41, players: 12, first_seen: '2026-12-01T23:45:00Z', last_seen: '2026-12-03T09:00:00Z',
  first_version: '1.0', last_version: '1.2', in_current: true, params: [],
};

it('defaults to Timeline except for the About URL', () => {
  expect(historyTab(undefined)).toBe('timeline');
  expect(historyTab('future')).toBe('timeline');
  expect(historyTab('about')).toBe('about');
});

it('keeps server order while searching names and descriptions and matches a linked name exactly', () => {
  const other = { ...event, name: 'LEVEL_ANALYSIS_DEBUG', description: '', count: 0 };
  const events = [event, other];
  expect(searchEvents(events, '  aNaLySiS ')).toEqual(events);
  expect(searchEvents(events, 'FINISHES')).toEqual([event]);
  expect(searchEvents(events, event.name, event.name)).toEqual([event]);
  expect(searchEvents(events, 'LEVEL', 'LEVEL')).toEqual([]);
  expect(searchEvents(events, '')).toBe(events);
});

it('links to the event chip with its observed dates and without saved dashboard filters', () => {
  const search = eventPlayerSearch(event, 60)!;
  expect(chipsFromSearch(search)).toEqual([{ kind: 'event', event: event.name }]);
  expect(eventLinkScope(search.chip, search.event_from, search.event_to)).toMatchObject({
    range: { from: '2026-12-02', to: '2026-12-03', preset: 'custom' },
    hideTest: false, versionMode: 'all', app_version: [], country: [],
  });
  expect(eventLinkScope(search.chip, '2026-02-30', search.event_to)).toBeUndefined();
  expect(eventPlayerSearch({ ...event, players: 0 })).toBeUndefined();
  expect(eventPlayerSearch({ ...event, first_seen: '2024-12-01T23:45:00Z' })).toBeUndefined();
});
