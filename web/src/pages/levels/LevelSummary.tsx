// The level table's answer strip: the levels worth a look. A click scrolls to that level's row.
import type { ReactElement } from 'react';
import { duration, number, shareText } from '@/lib/format';
import type { LevelHighlights, LevelOutlier, LevelOverview } from '@/lib/types';
import { levelHighlights } from './levelMath';

/**
 * The chips above the level table: the level that loses the most players and the other levels worth a look.
 * Each one scrolls to its row.
 */
export function LevelAnswer({ levels, highlights = levelHighlights(levels), minimum, outliers = [], onJump }: { levels: LevelOverview[]; highlights?: LevelHighlights; minimum: number; excludeReturners: boolean; outliers?: LevelOutlier[]; onJump: (level: number) => void }): ReactElement {
  const { largestDrop, failQuit, hardest, slowest } = highlights;
  const drop = largestDrop?.transition;
  const others = [
    // The owner prefers the chips to a sentence: the biggest drop is the first chip.
    { key: 'drop', label: 'Biggest drop', row: drop ? largestDrop : undefined, value: drop ? shareText(drop.total_drop, drop.drop_percent ?? 0) : '' },
    { key: 'quit', label: 'Most quit after failing', row: failQuit, value: failQuit?.transition?.fail_drop_percent == null ? '' : shareText(failQuit.transition.failed_left, failQuit.transition.fail_drop_percent) },
    { key: 'hard', label: 'Fewest finish', row: hardest, value: hardest ? shareText(hardest.completed, hardest.completion ?? 0) : '' },
    { key: 'slow', label: 'Slowest', row: slowest, value: slowest ? duration(slowest.median_seconds) : '' },
  ].filter((item) => item.row);
  // A level another chip or the sentence already names is not named again.
  const named = new Set(others.map((item) => item.row?.level));
  const fresh = outliers.filter((item) => !named.has(item.level));
  const odd = fresh[0];
  const oddTitle = odd ? `${odd.reasons.map((reason) => reason.words).join('; ')} (${odd.reasons[0]!.metric === 'fail_rate' ? 'failed tries' : 'players who went no further'})` : '';
  return (
    <div className="sumstrip levels-answer">
      {!others.length && !odd ? <p className="muted">No level has the {number(minimum)} players needed to name one yet.</p> : null}
      <span className="answer-others">
        {others.map((item) => <button key={item.key} type="button" className="answer-chip" onClick={() => onJump(item.row!.level)}><span>{item.label}</span><b>Level {item.row!.level}</b><em>{item.value}</em></button>)}
        {odd ? <button type="button" className="answer-chip" title={oddTitle} onClick={() => onJump(odd.level)}><span>{odd.reasons[0]!.metric === 'fail_rate' ? 'Fails far more than nearby' : 'Loses far more than nearby'}</span><b>Level {odd.level}</b><em>{shareText(odd.reasons[0]!.count, odd.reasons[0]!.value * 100)}</em></button> : null}
      </span>
    </div>
  );
}
