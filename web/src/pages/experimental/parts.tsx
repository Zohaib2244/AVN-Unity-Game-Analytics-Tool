// The pieces of the Experimental features page: the on/off switch, one game's row and the rollout checklist.
import { useEffect, useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { Tag } from '@avn/ui';
import { platformLabel } from '@/lib/format';
import { gamePath } from '@/lib/games';
import { RememberedDetails } from '@/components/Disclosure';
import { Ico } from '@/components/icons';
import { CHECKLIST, rolloutLine } from './model';
import type { ExperimentalGame } from './types';

/** Re-renders now and then so "2 h ago" keeps up with the clock while the page stays open. */
export function useTick(ms = 30_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(timer);
  }, [ms]);
  return now;
}

/** A real on/off switch: a button with the switch role, so keyboards and screen readers get it for free. */
export function Switch({ on, label, onChange, disabled, busy }: { on: boolean; label: string; onChange: (next: boolean) => void; disabled?: boolean; busy?: boolean }): ReactElement {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} aria-busy={busy || undefined} disabled={disabled || busy} className="ax-switch" onClick={() => onChange(!on)}>
      <span className="ax-switch-track" aria-hidden="true"><span className="ax-switch-thumb" /></span>
      <span className="ax-switch-word">{on ? 'On' : 'Off'}</span>
    </button>
  );
}

export function GameRow({ game, workspace, locked, busy, now, onSwitch }: { game: ExperimentalGame; workspace: string; locked: boolean; busy: boolean; now: number; onSwitch: (game: ExperimentalGame, next: boolean) => void }): ReactElement {
  const on = game.features.remote_config;
  const line = rolloutLine(game.rollout, now);
  return (
    <li className="ax-row" data-game={game.name} data-on={on || undefined}>
      <div className="ax-row-main">
        <div className="ax-row-name"><b>{game.name}</b><Tag kind="plain">{platformLabel(game.platform)}</Tag>{workspace ? <span className="muted small">{workspace}</span> : null}</div>
        {line.length ? <ul className="ax-row-line">{line.map((part) => <li key={part.text} className={part.tone ? `ax-${part.tone}` : undefined}>{part.text}</li>)}</ul> : null}
      </div>
      <div className="ax-row-actions">
        {on ? <Link className="button" to={gamePath(game, 'config')}>Open Config</Link> : null}
        <Switch on={on} label={`${game.name} · ${platformLabel(game.platform)}`} disabled={locked} busy={busy} onChange={(next) => onSwitch(game, next)} />
      </div>
    </li>
  );
}

/** The four rollout steps, behind a fold that stays closed until someone opens it (and remembers that). */
export function Checklist(): ReactElement {
  return (
    <RememberedDetails storageKey="avn-experimental-disclosures" name="rollout" className="panel ax-checklist"
      summary={<><span>How to roll out</span><Ico name="chevron" size={16} /></>}>
      <ol className="ax-steps">{CHECKLIST.map((step, index) => <li key={step}><span className="ax-step-n" aria-hidden="true">{index + 1}</span><span>{step}</span></li>)}</ol>
    </RememberedDetails>
  );
}
