import { describe, expect, it } from 'vitest';
import { languageName, languageText, addDays, countryText, daysBetween, duration, fileSize, monthEnd, number, relativeTime, shiftMonth, whenText } from './format';

describe('format', () => {
  it('relative time reads like a person', () => {
    const now = Date.now();
    expect(relativeTime(now - 10000)).toBe('just now');
    expect(relativeTime(now - 5 * 60000)).toBe('5 min ago');
    expect(relativeTime(now - 3 * 3600000)).toBe('3 h ago');
    expect(relativeTime(now - 2 * 86400000)).toBe('2 d ago');
  });
  it('days arithmetic is calendar-safe', () => {
    expect(addDays('2026-02-28', 1)).toBe('2026-03-01');
    expect(daysBetween('2026-01-01', '2026-01-31')).toBe(30);
    expect(monthEnd('2026-02-10')).toBe('2026-02-28');
    expect(shiftMonth('2026-01-31', 1)).toBe('2026-02-01');
  });
  it('sizes, durations and countries', () => {
    expect(fileSize(1500)).toBe('1 KB');
    expect(fileSize(2.5 * 1048576)).toBe('2.5 MB');
    expect(fileSize(0)).toBe('0 B');
    expect(fileSize(500)).toBe('500 B');
    expect(fileSize(1024 ** 3)).toBe('1.0 GB');
    expect(fileSize(-1.5 * 1048576)).toBe('1.5 MB');
    expect(duration(59)).toBe('59s');
    expect(duration(61)).toBe('1m 01s');
    expect(duration(3700)).toBe('1h 01m');
    expect(duration(null)).toBe('—');
    expect(number(1234567)).toBe('1,234,567');
    expect(countryText('XX')).toBe('Unknown country (XX)');
    expect(countryText(null)).toBe('—');
  });
  it('when: relative for the last week, a short date after, never a mix', () => {
    const now = Date.parse('2026-12-04T12:00:00Z');
    expect(whenText('2026-12-04T09:00:00Z', now)).toBe('3 h ago');
    expect(whenText('2026-12-01T12:00:00Z', now)).toBe('3 d ago');
    expect(whenText('2026-11-20T12:00:00Z', now)).toBe(new Date('2026-11-20T12:00:00Z').toLocaleDateString(undefined, { day: 'numeric', month: 'short' }));
    expect(whenText('2025-11-20T12:00:00Z', now)).toMatch(/2025/);
    expect(whenText('2026-12-31', now)).toBe(new Date('2026-12-31T00:00:00Z').toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' }));
    expect(whenText('2026-12-10T12:00:00Z', now)).not.toMatch(/ago/);
    expect(whenText(null, now)).toBe('—');
  });
});

describe('languages', () => {
  it('names a language tag and keeps what nothing can name', () => {
    expect(languageName('pt')).toBe('Portuguese');
    expect(languageName('zh-Hant')).toBe('Traditional Chinese');
    expect(languageName('unknown')).toBe('Unknown');
    expect(languageName('not a tag')).toBe('not a tag');
    expect(languageText('pt-BR')).toBe('Brazilian Portuguese (pt-BR)');
    expect(languageText(undefined)).toBe('');
  });
});
