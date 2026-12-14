import { describe, expect, it } from 'vitest';
import { draftFromRules, previewWords, rulesFromDraft } from './model';

describe('audience drafts', () => {
  it('keeps only the rules that were filled in and round-trips them', () => {
    const rules = { platforms: ['android'], countries: ['US', 'GB'], device_tiers: ['low' as const], ram_mb: { max: 3072 }, payer: false, level_completed: { min: 5, max: 20 }, organic: true, events: [{ event: 'Shop', missing: true }] };
    const draft = draftFromRules(rules);
    expect(rulesFromDraft(draft)).toEqual({ rules, error: '' });
    expect(rulesFromDraft(draftFromRules({}))).toEqual({ rules: {}, error: '' });
  });
  it('names what is wrong', () => {
    const draft = draftFromRules({});
    expect(rulesFromDraft({ ...draft, countries: 'United' }).error).toMatch(/two-letter/);
    expect(rulesFromDraft({ ...draft, level: { min: '9', max: '3' } }).error).toBe('Level completed: The minimum is above the maximum.');
    expect(rulesFromDraft({ ...draft, random: '0' }).error).toMatch(/percentage/);
  });
  it('says the preview in one sentence', () => {
    expect(previewWords({ available: true, players_30d: 1240, of_players_30d: 9800, players_7d: 812, new_per_day: 3.4, payers: 52, unchecked: [], note: '' }))
      .toBe('1,240 of 9,800 players seen in the last 30 days match: 812 this week, 3.4 new a day, 52 payers.');
    expect(previewWords({ available: false, reason: 'Still building.' })).toBe('Still building.');
  });
});
