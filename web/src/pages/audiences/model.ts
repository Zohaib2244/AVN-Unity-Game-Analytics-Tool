// The audience editor's form as text fields, to and from the rules the server keeps (AudienceRules).
import { countriesFrom, fromEventConditions, rangeFrom, splitList, toEventConditions, type AudienceEventRule } from '../experiments/model';
import type { AudiencePreview, AudienceRules, NumberRange } from '../experiments/types';

type Choice = '' | 'yes' | 'no';
export type RangeText = { min: string; max: string };
export type AudienceDraft = {
  platforms: string[]; countries: string; minVersion: string; maxVersion: string; tiers: Array<'low' | 'mid' | 'high'>;
  ram: RangeText; installed: RangeText; random: string;
  payer: Choice; revenue: RangeText; level: RangeText; active: RangeText; seen: RangeText;
  sources: string; campaigns: string; organic: Choice; events: AudienceEventRule[];
};

const rangeText = (range: NumberRange | null | undefined): RangeText => ({ min: range?.min != null ? String(range.min) : '', max: range?.max != null ? String(range.max) : '' });
const choice = (value: boolean | null | undefined): Choice => (value === true ? 'yes' : value === false ? 'no' : '');
const flag = (value: Choice): boolean | undefined => (value === 'yes' ? true : value === 'no' ? false : undefined);

export function draftFromRules(rules: AudienceRules = {}): AudienceDraft {
  return {
    platforms: rules.platforms ?? [], countries: (rules.countries ?? []).join(', '), minVersion: rules.min_version ?? '', maxVersion: rules.max_version ?? '',
    tiers: rules.device_tiers ?? [], ram: rangeText(rules.ram_mb), installed: rangeText(rules.days_since_install), random: rules.random_percent != null ? String(rules.random_percent) : '',
    payer: choice(rules.payer), revenue: rangeText(rules.lifetime_revenue), level: rangeText(rules.level_completed), active: rangeText(rules.active_days), seen: rangeText(rules.days_since_seen),
    sources: (rules.media_sources ?? []).join(', '), campaigns: (rules.campaigns ?? []).join(', '), organic: choice(rules.organic), events: fromEventConditions(rules.events),
  };
}

const RANGES: Array<[keyof AudienceDraft, keyof AudienceRules, string]> = [
  ['ram', 'ram_mb', 'RAM'], ['installed', 'days_since_install', 'Days since install'], ['revenue', 'lifetime_revenue', 'Revenue'],
  ['level', 'level_completed', 'Level completed'], ['active', 'active_days', 'Active days'], ['seen', 'days_since_seen', 'Days since seen'],
];

/** The rules a draft describes (only what was filled in), or the first thing wrong with it. */
export function rulesFromDraft(draft: AudienceDraft): { rules: AudienceRules; error: string } {
  const rules: AudienceRules = {};
  if (draft.platforms.length) rules.platforms = draft.platforms;
  const countries = countriesFrom(draft.countries);
  if (countries.error) return { rules, error: countries.error };
  if (countries.codes.length) rules.countries = countries.codes;
  if (draft.minVersion.trim()) rules.min_version = draft.minVersion.trim();
  if (draft.maxVersion.trim()) rules.max_version = draft.maxVersion.trim();
  if (draft.tiers.length) rules.device_tiers = draft.tiers;
  for (const [field, rule, label] of RANGES) {
    const text = draft[field] as RangeText;
    const { range, error } = rangeFrom(text.min, text.max);
    if (error) return { rules, error: `${label}: ${error}` };
    if (range) (rules as Record<string, unknown>)[rule] = range;
  }
  if (draft.random.trim()) {
    const percent = Number(draft.random);
    if (!(percent > 0 && percent <= 100)) return { rules, error: 'The random share is a percentage above 0, up to 100.' };
    rules.random_percent = percent;
  }
  const payer = flag(draft.payer);
  if (payer !== undefined) rules.payer = payer;
  const organic = flag(draft.organic);
  if (organic !== undefined) rules.organic = organic;
  const sources = splitList(draft.sources);
  if (sources.length) rules.media_sources = sources;
  const campaigns = draft.campaigns.split(',').map((item) => item.trim()).filter(Boolean);
  if (campaigns.length) rules.campaigns = campaigns;
  const events = toEventConditions(draft.events);
  if (events.error) return { rules, error: events.error };
  if (events.conditions.length) rules.events = events.conditions;
  return { rules, error: '' };
}

/** The size preview as one sentence. */
export function previewWords(preview: AudiencePreview): string {
  if (!preview.available) return preview.reason;
  const n = (value: number) => value.toLocaleString();
  const text = `${n(preview.players_30d)} of ${n(preview.of_players_30d)} players seen in the last 30 days match: ${n(preview.players_7d)} this week, ${preview.new_per_day.toLocaleString(undefined, { maximumFractionDigits: 1 })} new a day, ${n(preview.payers)} payer${preview.payers === 1 ? '' : 's'}.`;
  return preview.note ? `${text} ${preview.note}` : text;
}
