import { describe, expect, it } from 'vitest';
import { buildText, distinctShortIds, mergeLive, paramsText, sender, type LiveEvent } from './model';

const at = (n: number): LiveEvent => ({ cursor: n, event_id: `e${n}`, name: `n${n}`, client_ts: '', server_ts: '', user_id: null, device_id: 'd', session_id: null, app_version: '1', environment: null, params: {} });

describe('mergeLive', () => {
  it('puts the newest first and keeps no event twice', () => {
    const first = mergeLive([], [at(1), at(2)]);
    expect(first.map((item) => item.cursor)).toEqual([2, 1]);
    expect(mergeLive(first, [at(2), at(3)]).map((item) => item.cursor)).toEqual([3, 2, 1]);
  });
  it('drops the oldest past the cap', () => {
    expect(mergeLive([at(2), at(1)], [at(3), at(4)], 3).map((item) => item.cursor)).toEqual([4, 3, 2]);
  });
  it('returns the same list when nothing arrived', () => {
    const shown = [at(1)];
    expect(mergeLive(shown, [])).toBe(shown);
  });

  it('keeps newest first when an answer brings older events (after hiding a player)', () => {
    expect(mergeLive([at(9), at(8)], [at(3), at(5)]).map((item) => item.cursor)).toEqual([9, 8, 5, 3]);
  });
});

describe('words', () => {
  it('writes parameters on one line', () => {
    expect(paramsText({ LEVEL: 3, STATE: 'Failed', DATA: { a: 1 } })).toBe('LEVEL=3 · STATE=Failed · DATA={"a":1}');
  });
  it('names the user before the device', () => {
    expect(sender({ user_id: 'u', device_id: 'd' })).toBe('u');
    expect(sender({ user_id: null, device_id: null })).toBe('—');
  });
});

describe('buildText', () => {
  it('adds the environment only when there is one', () => {
    expect(buildText({ app_version: '2.4.0', environment: null })).toBe('2.4.0');
    expect(buildText({ app_version: '2.4.0', environment: 'editor' })).toBe('2.4.0 · editor');
  });
});

describe('distinctShortIds', () => {
  it('shows more of IDs that would look the same shortened', () => {
    const ids = distinctShortIds(['test-device-10-3c19ab36-f331-9881', 'test-device-11-3c19ab36-f331-9881', 'short-id']);
    expect(ids.get('short-id')).toBe('short-id');
    expect(ids.get('test-device-10-3c19ab36-f331-9881')).toBe('test-device-10-3…1-9881');
    expect(ids.get('test-device-11-3c19ab36-f331-9881')).toBe('test-device-11-3…1-9881');
  });
  it('keeps the usual short form when it is already distinct', () => {
    expect(distinctShortIds(['d00299b8e017a5eb3beabf6d474bffff']).get('d00299b8e017a5eb3beabf6d474bffff')).toBe('d00299b8…4bffff');
  });
});
