import { whenText } from '@/lib/format';
import { decisionWords, metricLabel, valueText } from '../experiments/model';
import type { Experiment, ExperimentDetail } from '../experiments/types';

export function stoppedBySafety(test: Pick<Experiment, 'end_reason'>): boolean {
  return test.end_reason === 'safety';
}

/** How far a test without an answer has got, and why it may look slow on its first day. */
function soFar(players: number, rampUntil: string | null): string {
  const reached = players ? `${players.toLocaleString('en-US')} ${players === 1 ? 'player' : 'players'} so far.` : 'No player has reached the test yet.';
  return rampUntil && Date.parse(rampUntil) > Date.now() ? `${reached} For its first day it takes only a small share, as a safety step.` : reached;
}

export function resultAnswer(test: ExperimentDetail, audienceName: string | null): { lead: string; confidence?: string; next?: string } {
  const names = Object.fromEntries(test.variants.map((variant) => [variant.id, variant.name]));
  if (test.decision) return { lead: decisionWords(test.decision, names, audienceName) };
  if (stoppedBySafety(test)) {
    const detail = test.alerts.find((alert) => alert.kind === 'safety')?.message;
    return {
      lead: 'Stopped by a safety check',
      confidence: detail?.replace(/^Stopped by a safety check: /, '').replace(/ Every player is back on the control values\.$/, ''),
      next: 'Keep the current values.',
    };
  }
  const { results } = test;
  if (results?.state === 'broken') return {
    lead: 'The player split is unreliable',
    next: 'Check that each build reads the test values and reports applying them.',
  };
  const goal = results?.metrics[test.goal];
  const control = test.variants[0];
  const candidates = test.variants.slice(1).filter((variant) => goal?.vs_control[variant.id]);
  const best = candidates.reduce<(typeof candidates)[number] | undefined>((leader, variant) => (
    !leader || goal!.vs_control[variant.id]!.chance_better > goal!.vs_control[leader.id]!.chance_better ? variant : leader
  ), undefined);
  const comparison = best && goal?.vs_control[best.id];
  const next = test.status === 'finishing' ? `No new players join. The final verdict comes ${test.results_at ? whenText(test.results_at) : 'when they have finished'}.`
    : test.status === 'ended'
    ? results?.recommended && results.recommended !== control?.id ? 'Review the result before publishing the winning value.' : 'Keep the current values.'
    : test.status === 'paused' ? 'Resume to collect more results, or stop the test.'
    : results?.recommended ? 'The test is ready for a decision.'
    : 'Let the test collect more results.';
  if (!comparison || !best || !control) return {
    lead: test.status === 'ended' ? 'No clear winner' : 'Waiting for enough results',
    ...(test.status === 'running' || test.status === 'finishing' ? { confidence: soFar(results?.players ?? 0, test.ramp_until) } : {}),
    next,
  };

  const controlAhead = comparison.chance_better < 0.5;
  const leading = controlAhead ? control : best;
  const values = Object.values(leading.values).map(valueText).join(', ');
  const name = leading.name === 'New value' && values ? `New value (${values})` : leading.name;
  const chance = controlAhead ? 1 - comparison.chance_better : comparison.chance_better;
  const comparedWith = controlAhead ? best.name : control.name;
  const tied = comparison.difference === 0 || comparison.chance_better === 0.5;
  return {
    lead: tied ? 'No value is ahead' : `${name} is ahead on ${metricLabel(test.goal)}`,
    confidence: tied ? 'The results so far are too close to call.' : `About ${Math.round(chance * 100)}% chance of beating ${comparedWith}.`,
    next,
  };
}
