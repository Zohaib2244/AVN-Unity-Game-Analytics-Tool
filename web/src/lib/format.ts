// Numbers, dates and words shared by every page.

export const number = (value: number | null | undefined): string => new Intl.NumberFormat().format(value || 0);
export const percent = (value: number | string): string => `${Number(value).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
/** A percentage in a column: always one decimal, so the figures line up (8.0%, not 8%). */
export const percentFixed = (value: number | string): string => `${Number(value).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
/** A share in running text: the count, then the percentage (“412 · 28.9%”); in a table use the Share component. */
export const shareText = (part: number, share: number): string => `${Number(part).toLocaleString()} · ${percentFixed(share)}`;
/** One written form for a date with its time on every page: day, short month, year, then the time. */
const DATE_TIME = { day: 'numeric', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit' } as const;
export const displayDate = (value: string | null | undefined): string => (value ? new Date(value).toLocaleString(undefined, DATE_TIME) : 'No events yet');
/** Bytes on disk, written one way on every page: "812 B", "40 KB", "2.5 MB", "1.4 GB" (1 KB = 1,024 bytes; the sign is the caller's). */
export function fileSize(value: number): string {
  const bytes = Math.abs(value || 0);
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 ** 2) return `${number(Math.round(bytes / 1024))} KB`;
  const units = ['MB', 'GB', 'TB', 'PB'];
  let scaled = bytes / 1024 ** 2;
  let unit = 0;
  while (scaled >= 1024 && unit < units.length - 1) { scaled /= 1024; unit += 1; }
  return `${scaled.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ${units[unit]}`;
}
export const platformLabel = (platform: string): string => ({ android: 'Android', ios: 'iOS' } as Record<string, string>)[platform] || platform;
export const plural = (count: number, word: string, many = `${word}s`): string => `${number(count)} ${count === 1 ? word : many}`;

export const localTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local time';
export const localTimezoneOffset = (): number => -new Date().getTimezoneOffset();

/* ─── Days (YYYY-MM-DD, local calendar) ─── */
export function today(): string {
  const parts = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date());
  const value = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${value.year}-${value.month}-${value.day}`;
}
export const addDays = (value: string, days: number): string => { const date = new Date(`${value}T00:00:00Z`); date.setUTCDate(date.getUTCDate() + days); return date.toISOString().slice(0, 10); };
export const daysBetween = (from: string, to: string): number => Math.round((Date.parse(to) - Date.parse(from)) / 86400000);
export const monthStart = (value: string): string => `${value.slice(0, 8)}01`;
export const monthEnd = (value: string): string => { const date = new Date(`${value}T00:00:00Z`); return new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).toISOString().slice(0, 10); };
export const shiftMonth = (value: string, months: number): string => { const date = new Date(`${value}T00:00:00Z`); return new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + months, 1)).toISOString().slice(0, 10); };
export const prettyDay = (value: string): string => new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
export const shortDay = (value: string): string => new Date(`${value}T00:00:00Z`).toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' });
export const dayToDate = (value: string): Date => { const [y, m, d] = value.split('-').map(Number); return new Date(y!, (m ?? 1) - 1, d ?? 1); };
export const dateToDay = (date: Date): string => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;

/* ─── Time of day, durations ─── */
export type Timezone = 'local' | 'utc';
const timeZoneOptions = (timezone: Timezone) => (timezone === 'utc' ? { timeZone: 'UTC' } : {});
export const clock = (value: string, timezone: Timezone = 'local'): string => new Date(value).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', ...timeZoneOptions(timezone) });
export const analysisDate = (value: string | null | undefined, timezone: Timezone = 'local'): string => (value ? new Date(value).toLocaleString(undefined, { ...DATE_TIME, ...timeZoneOptions(timezone) }) : 'No events yet');
export function duration(seconds: number | null | undefined): string {
  if (seconds == null) return '—';
  const value = Math.round(seconds);
  if (value < 60) return `${value}s`;
  if (value < 3600) return `${Math.floor(value / 60)}m ${String(value % 60).padStart(2, '0')}s`;
  if (value < 86400) return `${Math.floor(value / 3600)}h ${String(Math.floor((value % 3600) / 60)).padStart(2, '0')}m`;
  return `${Math.floor(value / 86400)}d ${Math.floor((value % 86400) / 3600)}h`;
}
export const relativeTime = (ms: number, now = Date.now()): string => { const s = Math.round((now - ms) / 1000); return s < 45 ? 'just now' : s < 3600 ? `${Math.round(s / 60)} min ago` : s < 86400 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`; };
export const agoText = (value: string | null | undefined): string => (value ? relativeTime(Date.parse(value)) : 'never');
/**
 * One way to say when: "3 h ago" for the last week, otherwise a short date ("4 Dec", with the year when
 * it isn't this one). A date without a time ("2026-12-31", a deadline) is always the short date.
 */
export function whenText(value: string | null | undefined, now = Date.now()): string {
  const at = value ? Date.parse(value) : NaN;
  if (!Number.isFinite(at)) return '—';
  const dateOnly = /^\d{4}-\d{2}-\d{2}$/.test(value!);
  if (!dateOnly && now - at >= 0 && now - at < 7 * 86_400_000) return relativeTime(at, now);
  const date = new Date(at);
  const thisYear = date.getFullYear() === new Date(now).getFullYear();
  return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', ...(thisYear ? {} : { year: 'numeric' }), ...(dateOnly ? { timeZone: 'UTC' } : {}) });
}

/* ─── Countries: show names, not two-letter codes ─── */
const COUNTRY_SPECIAL: Record<string, string> = { XX: 'Unknown country', T1: 'Tor network', unknown: 'Unknown country' };
const COUNTRY_NAMES = (() => { try { return new Intl.DisplayNames(['en'], { type: 'region' }); } catch { return null; } })();
export function countryName(code: string | null | undefined): string {
  if (!code) return '';
  if (COUNTRY_SPECIAL[code]) return COUNTRY_SPECIAL[code]!;
  try { return COUNTRY_NAMES?.of(String(code).toUpperCase()) || code; } catch { return code; }
}
export const countryText = (code: string | null | undefined): string => (code && countryName(code) !== code ? `${countryName(code)} (${code})` : code || '—');

/* ─── Languages: the device's language tag ("pt-BR") as a name ─── */
const LANGUAGE_NAMES = (() => { try { return new Intl.DisplayNames(['en'], { type: 'language' }); } catch { return null; } })();
/** "Portuguese"; a tag nothing can name is shown as sent. */
export function languageName(tag: string | null | undefined): string {
  if (!tag) return '';
  if (tag === 'unknown') return 'Unknown';
  try { return LANGUAGE_NAMES?.of(tag) || tag; } catch { return tag; }
}
export const languageText = (tag: string | null | undefined): string => (tag && languageName(tag) !== tag ? `${languageName(tag)} (${tag})` : tag || '');

export const dimensionText = (dimension: string, value: string): string => (dimension === 'country' ? countryText(value) : value);

export const shortId = (id: string): string => (id.length > 18 ? `${id.slice(0, 8)}…${id.slice(-6)}` : id);
export const propertyLabel = (key: string): string => key.replace(/_/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase());
