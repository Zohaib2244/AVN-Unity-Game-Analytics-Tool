import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { matchGames, rolloutLine, sortGames, summaryText } from './model';
import type { ExperimentalGame, Rollout } from './types';

const game = (name: string, on: boolean, rollout: ExperimentalGame['rollout'] = null, platform = 'android'): ExperimentalGame => ({ id: name, name, platform, workspace_id: 'w', features: { remote_config: on }, rollout });
const rollout = (extra: Partial<Rollout> = {}): Rollout => ({ published_version: 3, published_at: '2026-12-04T10:00:00Z', variables: 4, builds: 2, last_build_seen: '2026-12-03T12:00:00Z', running_tests: 1, ai_mode: 'propose', kill: false, ...extra });
const now = Date.parse('2026-12-04T12:00:00Z');
beforeAll(() => { vi.useFakeTimers(); vi.setSystemTime(now); });
afterAll(() => vi.useRealTimers());

describe('summaryText', () => {
  it('counts the games that have it', () => {
    expect(summaryText('Remote Config', { forced_on: false, games: [game('A', true), game('B', false), game('C', false)] })).toBe('Remote Config is on for 1 of 3 games. A game that’s off gets no config.');
    expect(summaryText('Remote Config', { forced_on: false, games: [game('A', true)] })).toContain('Remote Config is on for 1 of 1 game.');
    expect(summaryText('Remote Config', { forced_on: false, games: [game('A', false), game('B', false)] })).toBe('Remote Config is off for all 2 games, so none gets config.');
  });
  it('says so when the server forces it on', () => {
    expect(summaryText('Remote Config', { forced_on: true, games: [game('A', true), game('B', true)] })).toContain('every game on this server');
  });
});

describe('sortGames', () => {
  it('orders by name whether a game is on or off, so a toggled row stays put, and leaves the input alone', () => {
    const input = [game('Zed', false), game('Bee', true), game('Ace', false), game('Cat', true)];
    expect(sortGames(input).map((item) => item.name)).toEqual(['Ace', 'Bee', 'Cat', 'Zed']);
    expect(input.map((item) => item.name)).toEqual(['Zed', 'Bee', 'Ace', 'Cat']);
    const toggled = input.map((item) => (item.name === 'Ace' ? game('Ace', true) : item));
    expect(sortGames(toggled).map((item) => item.name)).toEqual(['Ace', 'Bee', 'Cat', 'Zed']);
  });
  it('orders numbers in names as numbers', () => {
    expect(sortGames([game('Game 10', false), game('Game 2', false), game('Game 1', false)]).map((item) => item.name)).toEqual(['Game 1', 'Game 2', 'Game 10']);
  });
  it('keeps platforms of one name in a steady order', () => {
    expect(sortGames([game('Disc', true, null, 'ios'), game('Disc', true, null, 'android')]).map((item) => item.platform)).toEqual(['android', 'ios']);
  });
});

describe('rolloutLine', () => {
  it('says nothing for a turned-off game: the summary says it once', () => {
    expect(rolloutLine(null)).toEqual([]);
  });
  const texts = (value: ExperimentalGame['rollout']) => rolloutLine(value, now).map((part) => part.text);
  const tones = (value: ExperimentalGame['rollout']) => rolloutLine(value, now).filter((part) => part.tone).map((part) => `${part.tone}:${part.text.split(':')[0]}`);
  it('tells the whole story of a healthy rollout', () => {
    expect(texts(rollout())).toEqual(['Version 3 published 2 h ago', '4 variables', '2 builds have asked for config, the latest 1 d ago', '1 test running', 'AI proposals: on']);
    expect(tones(rollout())).toEqual([]);
  });
  it('says what to do when nothing is published', () => {
    const value = rollout({ published_version: null, published_at: null, variables: 0 });
    expect(texts(value)[0]).toBe('Nothing published yet: add variables on the Config page');
    expect(tones(value)).toEqual(['warn:Nothing published yet']);
  });
  it('says the SDK is the next step when no build has asked', () => {
    const value = rollout({ builds: 0, last_build_seen: null });
    expect(texts(value)).toContain('No build has asked for config yet: the SDK changes are needed');
    expect(tones(value)).toEqual(['warn:No build has asked for config yet']);
  });
  it('leads with the kill switch', () => {
    expect(texts(rollout({ kill: true }))[0]).toBe('Kill switch is ON: every player gets defaults');
    expect(tones(rollout({ kill: true }))).toEqual(['bad:Kill switch is ON']);
  });
  it('words the AI setting and singular builds', () => {
    expect(texts(rollout({ ai_mode: 'advise', builds: 1, running_tests: 0 })).slice(-2)).toEqual(['1 build has asked for config, the latest 1 d ago', 'AI proposals: advice only']);
    expect(texts(rollout({ ai_mode: 'off' })).at(-1)).toBe('AI proposals: off');
  });
  it('shows a game that could not be read', () => {
    expect(rolloutLine({ error: 'x' })[0]?.tone).toBe('bad');
  });
});

describe('matchGames', () => {
  const list = [game('Disc Smash', true), game('Tile Pop', false, null, 'ios'), game('Disc Run', false)];
  it('keeps every game whose name, platform or workspace holds every word', () => {
    expect(matchGames(list, '').map((item) => item.name)).toEqual(['Disc Smash', 'Tile Pop', 'Disc Run']);
    expect(matchGames(list, 'disc').map((item) => item.name)).toEqual(['Disc Smash', 'Disc Run']);
    expect(matchGames(list, 'tile ios').map((item) => item.name)).toEqual(['Tile Pop']);
    expect(matchGames(list, 'zzz')).toEqual([]);
    expect(matchGames(list, 'north', (item) => (item.name === 'Disc Run' ? 'North' : '')).map((item) => item.name)).toEqual(['Disc Run']);
  });
});
