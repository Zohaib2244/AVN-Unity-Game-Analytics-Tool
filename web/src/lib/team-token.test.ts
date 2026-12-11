import { describe, expect, it } from 'vitest';
import { maskedToken, tokenStatusNote } from './connect-token';
import { accessOf, gamesLabel } from './team-games';

describe('connect token words', () => {
  it('masks with a fixed run of dots that does not leak the length', () => {
    expect(maskedToken('avnp_AbCd')).toBe(`avnp_AbCd${'•'.repeat(24)}`);
    expect(maskedToken(null).startsWith('avnp_')).toBe(true);
  });
  it('says what to do when there is no token', () => {
    expect(tokenStatusNote({ active: false, created_at: null })).toBe('Make one for the plugin.');
    expect(tokenStatusNote({ active: true, created_at: '2026-12-01T10:00:00Z' }).startsWith('since ')).toBe(true);
  });
});

describe('member game access', () => {
  const known = new Set(['a', 'b']);
  it('reads All games for a member set to all games in this workspace only', () => {
    expect(accessOf({ all_games: ['w1'] }, 'w1')).toBe('all');
    expect(accessOf({ all_games: ['w1'] }, 'w2')).toBe('list');
    expect(gamesLabel({ all_games: ['w1'], game_ids: [] }, 'w1', known)).toBe('All games');
  });
  it('counts a list against the games still in the workspace', () => {
    expect(gamesLabel({ all_games: [], game_ids: ['a', 'zzz'] }, 'w1', known)).toBe('1 game');
    expect(gamesLabel({ all_games: [], game_ids: ['a', 'b'] }, 'w1', known)).toBe('2 games');
    expect(gamesLabel({ all_games: [], game_ids: [] }, 'w1', known)).toBe('None yet');
  });
});
