import { describe, expect, it } from 'vitest';
import { checkJson, compactJson, prettyJson, valueGlance } from './json';

describe('json helpers', () => {
  it('describes valid JSON in words', () => {
    expect(checkJson('{"a":1,"b":2}')).toEqual({ ok: true, summary: 'an object with 2 keys' });
    expect(checkJson('[1]')).toEqual({ ok: true, summary: 'a list of 1 item' });
  });
  it('explains a mistake in plain words', () => {
    const result = checkJson('{"a":');
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.message).toMatch(/^Not valid JSON yet/);
    expect(checkJson('  ').ok).toBe(false);
  });
  it('formats and compacts', () => {
    expect(prettyJson('{"a":[1,2]}')).toContain('\n');
    expect(compactJson('{\n "a": 1\n}')).toBe('{"a":1}');
    expect(prettyJson('nope')).toBeNull();
  });
  it('gives a short glance at a long value', () => {
    expect(valueGlance({ a: 1, b: 2 }, 40)).toBe('2 keys · {"a":1,"b":2}');
    expect(valueGlance(5, 40)).toBe('5');
    expect(valueGlance('x'.repeat(100), 10)).toHaveLength(10);
  });
});
