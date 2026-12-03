import { useRef, useState, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { Button, Popover } from '@avn/ui';
import { CopyButton } from '@/components/CopyButton';
import { Ico } from '@/components/icons';
import { shortId } from '@/lib/format';

export function PlayerActions({ player, short, full, onOnly, onHide }: {
  player: string;
  /** The shortened ID shown in the table (distinct from the other players shown). */
  short?: string;
  full?: boolean;
  onOnly: (id: string) => void;
  onHide: (id: string) => void;
}): ReactElement {
  return (
    <span className="live-player" onClick={(event) => event.stopPropagation()}>
      <span className="live-player-id" title={player}>{full ? player : short ?? shortId(player)}</span>
      <span className="live-player-actions">
        <CopyButton text={player} label="Copy player ID" done="Player ID copied." />
        <Button variant="ghost" size="sm" aria-label="Only this player" title="Only this player" onClick={() => onOnly(player)}><Ico name="funnel" size={16} /></Button>
        <Button variant="ghost" size="sm" aria-label="Hide this player" title="Hide this player" onClick={() => onHide(player)}><Ico name="ban" size={16} /></Button>
      </span>
    </span>
  );
}

export function HiddenPlayers({ players, onChange }: {
  players: string[];
  onChange: (players: string[]) => void;
}): ReactElement | null {
  const button = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  if (!players.length) return null;
  const clear = () => { setOpen(false); onChange([]); };
  return (
    <span className="filter-chip">
      <button type="button" ref={button} className="filter-chip-open" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(!open)}>Hiding {players.length} {players.length === 1 ? 'player' : 'players'}</button>
      <button type="button" className="filter-chip-x" aria-label="Show all hidden players" title="Show all hidden players" onClick={clear}><Ico name="close" size={13} /></button>
      {open ? createPortal(
        <Popover open={open} onClose={() => setOpen(false)} position="fixed" width={272} anchor={button} className="live-hidden-pop">
          <div className="pop-scroll">
            {players.map((id) => (
              <button type="button" className="opt" key={id} title={id} aria-label={`Unhide ${id}`} onClick={() => { if (players.length === 1) clear(); else onChange(players.filter((player) => player !== id)); }}>
                <span className="ot">{id}</span><Ico name="close" size={14} />
              </button>
            ))}
          </div>
        </Popover>, document.body,
      ) : null}
    </span>
  );
}
