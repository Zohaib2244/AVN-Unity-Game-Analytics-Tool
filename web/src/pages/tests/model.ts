// The guided "New test" draft: kept as typed text, checked one step at a time, turned into the body the
// server takes (ExperimentIn), and read back from a saved draft for editing.
import { number } from '@/lib/format';
import { boundsError, parseValue, valueInput } from '../experiments/model';
import type { ExperimentDefinition, Guardrail, MetricName, QueueTimes, Variable } from '../experiments/types';

export const STEPS = ['What to change', 'Values to compare', 'Who sees it', 'What counts as winning'] as const;
export const VARIANT_IDS = ['A', 'B', 'C', 'D', 'E'];

/** `split` is this variant's percentage of the test's players; all empty means an equal split. */
export type VariantDraft = { id: string; name: string; texts: Record<string, string>; split?: string };
export type GuardDraft = { metric: MetricName; drop: string };
export type TestDraft = {
  name: string; hypothesis: string; keys: string[]; variants: VariantDraft[];
  audience: string; share: string; enrol: 'new' | 'all'; kind: 'ab' | 'bandit'; removeProtected: boolean; includeBuyers: boolean;
  goal: MetricName; guards: GuardDraft[]; minDays: string; maxDays: string; useLearnings: boolean; change: string; lossThreshold?: number;
};

export const blankDraft = (): TestDraft => ({
  name: '', hypothesis: '', keys: [], variants: [{ id: 'A', name: 'Current values', texts: {} }, { id: 'B', name: 'New value', texts: {} }],
  audience: '', share: '100', enrol: 'new', kind: 'ab', removeProtected: true, includeBuyers: false,
  goal: 'retention_d1', guards: [{ metric: 'bad_exit_rate', drop: '10' }], minDays: '7', maxDays: '42', useLearnings: false, change: '10',
});

export function draftFromTest(test: ExperimentDefinition, variables: Variable[]): TestDraft {
  const types = Object.fromEntries(variables.map((item) => [item.key, item.type]));
  const keys = [...new Set(test.variants.flatMap((variant) => Object.keys(variant.values)))].sort();
  const weights = test.variants.map((variant) => variant.weight ?? 1);
  const total = weights.reduce((sum, weight) => sum + weight, 0);
  const uneven = weights.some((weight) => weight !== weights[0]);
  return {
    name: test.name, hypothesis: test.hypothesis, keys,
    variants: test.variants.map((variant, index) => ({ id: variant.id, name: variant.name, split: uneven ? String(Math.round((weights[index]! / total) * 1000) / 10) : undefined, texts: Object.fromEntries(Object.entries(variant.values).map(([key, value]) => [key, valueInput(types[key] ?? 'string', value)])) })),
    audience: test.audience_id ?? '', share: String(test.share_percent), enrol: test.enrol, kind: test.kind, removeProtected: test.remove_when_protected, includeBuyers: test.include_buyers ?? false,
    goal: test.goal, guards: test.guardrails.map((guard) => ({ metric: guard.metric, drop: String(Math.round(guard.max_drop * 1000) / 10) })),
    minDays: String(test.min_days), maxDays: String(test.max_days), useLearnings: test.use_learnings, change: '10', lossThreshold: test.loss_threshold,
  };
}

const customSplit = (draft: TestDraft): boolean => draft.variants.some((variant) => variant.split?.trim());

/** What is wrong on one step, or ''. */
export function stepError(draft: TestDraft, step: number, variables: Variable[]): string {
  if (step === 0) {
    if (!draft.name.trim()) return 'Give the test a name.';
    if (!draft.keys.length) return 'Choose at least one variable to change.';
    if (!draft.hypothesis.trim()) return 'Say what you expect and why. Everyone who reads this test later starts from it.';
    return '';
  }
  if (step === 1) {
    for (const variant of draft.variants) {
      if (!variant.name.trim()) return `Name variant ${variant.id}.`;
      for (const key of draft.keys) {
        const variable = variables.find((item) => item.key === key);
        if (!variable) return `${key} isn’t a variable any more.`;
        const text = variant.texts[key];
        if (variant === draft.variants[0] && text === undefined) continue;
        const parsed = parseValue(variable.type, text ?? '');
        if (!parsed.ok) return `${variant.name || variant.id}, ${key}: ${parsed.error}`;
        const outside = boundsError(variable, parsed.value);
        if (outside) return `${variant.name || variant.id}, ${key}: ${outside}`;
      }
    }
    return '';
  }
  if (step === 2) {
    const share = Number(draft.share);
    if (!(share > 0 && share <= 100)) return 'The share is a percentage above 0, up to 100.';
    if (customSplit(draft)) {
      const parts = draft.variants.map((variant) => Number(variant.split));
      if (parts.some((part) => !(part > 0))) return 'Give every variant a share above 0%, or leave all of them empty.';
      if (Math.abs(parts.reduce((sum, part) => sum + part, 0) - 100) > 0.5) return 'The split between variants adds up to 100%.';
    }
    return '';
  }
  if (step === 3) {
    if (draft.guards.some((guard) => guard.metric === draft.goal)) return 'The goal can’t also be a safety check.';
    if (new Set(draft.guards.map((guard) => guard.metric)).size !== draft.guards.length) return 'Each safety check once.';
    if (draft.guards.some((guard) => !(Number(guard.drop) > 0 && Number(guard.drop) <= 100))) return 'A safety check stops the test at a drop above 0%, up to 100%.';
    const min = Number(draft.minDays);
    const max = Number(draft.maxDays);
    if (!Number.isInteger(min) || min < 1 || min > 90) return 'The shortest length is 1 to 90 days.';
    if (!Number.isInteger(max) || max < 1 || max > 180) return 'The longest length is 1 to 180 days.';
    if (max < min) return 'The longest length is shorter than the shortest.';
    return '';
  }
  return '';
}

/** The first step with something wrong, or -1. */
export const firstError = (draft: TestDraft, variables: Variable[]): number => [0, 1, 2, 3].find((step) => stepError(draft, step, variables)) ?? -1;

/** The body for POST/PUT experiments (call once every step is valid). */
export function testBody(draft: TestDraft, variables: Variable[]): ExperimentDefinition {
  const types = Object.fromEntries(variables.map((item) => [item.key, item.type]));
  const guardrails: Guardrail[] = draft.guards.map((guard) => ({ metric: guard.metric, max_drop: Number(guard.drop) / 100 }));
  return {
    name: draft.name.trim(), hypothesis: draft.hypothesis, audience_id: draft.audience || null, share_percent: Number(draft.share),
    variants: draft.variants.map((variant, index) => ({
      id: variant.id, name: variant.name.trim() || variant.id,
      weight: customSplit(draft) ? Number(variant.split) : undefined,
      values: Object.fromEntries(draft.keys.filter((key) => index !== 0 || variant.texts[key] !== undefined).map((key) => {
        const parsed = parseValue(types[key] ?? 'string', variant.texts[key] ?? '');
        return [key, parsed.ok ? parsed.value : null];
      })),
    })),
    goal: draft.goal, guardrails, enrol: draft.enrol, kind: draft.kind, min_days: Number(draft.minDays), max_days: Number(draft.maxDays),
    remove_when_protected: draft.removeProtected, include_buyers: draft.includeBuyers, use_learnings: draft.useLearnings, loss_threshold: draft.lossThreshold,
  };
}

export function addVariant(draft: TestDraft): TestDraft {
  const id = VARIANT_IDS.find((item) => !draft.variants.some((variant) => variant.id === item));
  return id ? { ...draft, variants: [...draft.variants, { id, name: '', texts: {} }] } : draft;
}

/** "In about 12 days"; "Within 72 days" when something before it can only be bounded. */
export function startsWords(times: QueueTimes | undefined): string {
  if (times?.after) return `After you decide “${times.after}”`;
  if (!times?.starts_in) return '—';
  const { days, most } = times.starts_in;
  if (days < 1) return 'Soon';
  return `${most ? 'Within' : 'In about'} ${number(days)} day${days === 1 ? '' : 's'}`;
}

export const takesWords = (times: QueueTimes | undefined): string => (times ? `${times.most ? 'Up to' : 'About'} ${number(times.days)} day${times.days === 1 ? '' : 's'}` : '—');
