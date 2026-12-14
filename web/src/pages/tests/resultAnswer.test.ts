import { describe, expect, it } from 'vitest';
import { abTestsFixture } from '../../../e2e/ab-tests-fixture';
import type { ExperimentDetail } from '../experiments/types';
import { resultAnswer } from './resultAnswer';

const test = (id: string) => abTestsFixture(`/v1/games/demo/experiments/${id}`) as ExperimentDetail;

describe('the result answer', () => {
  it('shows who is ahead, the confidence and the next step while collecting', () => {
    expect(resultAnswer(test('running'), null)).toEqual({
      lead: 'Short tutorial is ahead on Day-1 retention',
      confidence: 'About 99% chance of beating Current values.',
      next: 'Let the test collect more results.',
    });
  });

  it('prioritizes the safety stop even if the goal had a winner and its alert was seen', () => {
    const answer = resultAnswer(test('safety'), null);
    expect(answer.lead).toBe('Stopped by a safety check');
    expect(answer.confidence).toContain('worse on bad exits');
    expect(answer.next).toBe('Keep the current values.');
  });

  it('withholds a winner when the split is unreliable', () => {
    const running = test('running');
    expect(resultAnswer({ ...running, results: { ...running.results!, state: 'broken' } }, null).lead).toBe('The player split is unreliable');
  });
});
