import { useRef, useState, type ReactElement } from 'react';
import { Popover } from '@avn/ui';
import { Ico } from '@/components/icons';
import { LEVEL_SCOPES, type LevelNavigation, type LevelScope } from './levelMath';

/** Visible wherever the Levels scope or drop counts apply, including a level's player list. */
export function LevelScopeControls({ nav, onChange }: {
  nav: LevelNavigation; onChange: (patch: Partial<LevelNavigation>) => void;
}): ReactElement {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const said = `${LEVEL_SCOPES[nav.scope]}${nav.excludeReturners ? ' · no returners' : ''}`;
  return (
    <>
    <button ref={button} type="button" className="btn" aria-haspopup="dialog" aria-expanded={open} title="Which players the numbers count" onClick={() => setOpen((value) => !value)}>
      <Ico name={nav.scope === 'all' ? 'users' : 'user-plus'} size={14} /> {said}
    </button>
    <Popover position="fixed" open={open} onClose={() => setOpen(false)} anchor={button} width={320} className="scope-pop">
    <div className="pop-scroll level-scope-controls">
      <div className="segmented" role="group" aria-label="Which players">
        {(Object.entries(LEVEL_SCOPES) as Array<[LevelScope, string]>).map(([key, label]) => (
          <button key={key} type="button" aria-pressed={nav.scope === key} onClick={() => onChange({ scope: key })}><Ico name={key === 'all' ? 'users' : 'user-plus'} size={14} />{label}</button>
        ))}
      </div>
      <label className="inline-field level-return-option" title="Count only players with no later session after their first matching activity in this date range.">
        <input type="checkbox" className="cb-in" checked={nav.excludeReturners} onChange={(event) => onChange({ excludeReturners: event.target.checked })} />
        <span>Exclude players who came back</span>
      </label>
    </div>
    </Popover>
    </>
  );
}
