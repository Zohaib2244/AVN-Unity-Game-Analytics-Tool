// Audiences: named groups of players for overrides, tests and protection. Who is kept out of tests first
// (protected players and the holdout), then every audience with its size and what uses it; the editor
// opens in a drawer with a live size preview.
import { useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { Button, Tag } from '@avn/ui';
import { number, whenText } from '@/lib/format';
import { gamePath } from '@/lib/games';
import { storeSet } from '@/lib/store';
import type { Game } from '@/lib/types';
import { Empty, Heading, Skeleton } from '@/components/feedback';
import { rulesSummary } from './experiments/model';
import { RemoteConfigGate, Region, audiencesPath, isOff, useAudiences, useConfig, useRoles } from './experiments/parts';
import type { Audience, ConfigSettings } from './experiments/types';
import { AudienceEditor } from './audiences/AudienceEditor';

function protectionWords(players: number | null, settings: ConfigSettings | undefined): string {
  const kinds = settings ? [
    settings.protect_payers ? 'payers' : '',
    settings.protect_new_paid_days ? `paid installs, first ${settings.protect_new_paid_days} days` : '',
    settings.protect_countries.length ? `players in ${settings.protect_countries.join(', ')}` : '',
  ].filter(Boolean) : [];
  const who = players == null ? 'Kept out of tests' : `${number(players)} player${players === 1 ? '' : 's'} kept out of tests`;
  const holdout = settings ? ` · ${settings.holdout_percent}% of players held out of every test` : '';
  return `${who}: ${[...kinds, 'protected audiences'].join(', ')}${holdout}.`;
}

export function AudiencesPage({ game }: { game: Game }): ReactElement {
  return <RemoteConfigGate game={game} title="Audiences"><AudiencesBody game={game} /></RemoteConfigGate>;
}

function AudiencesBody({ game }: { game: Game }): ReactElement {
  const { lead } = useRoles();
  const query = useAudiences(game);
  const config = useConfig(game);
  const [editing, setEditing] = useState<Audience | null | undefined>(undefined);
  return (
    <>
      <Heading title="Audiences" actions={isOff(query) ? null : <Button variant="primary" icon="plus" onClick={() => setEditing(null)}>New audience</Button>} />
      <Region query={query} path={audiencesPath(game)} skeleton={<Skeleton rows={5} columns={5} />}>{(data) => {
        const counted = data.audiences.some((item) => item.members != null); // a column of dashes says nothing
        const used = data.audiences.some((item) => item.used_by_overrides || item.used_by_tests.length > 0);
        return (
        <>
          <div className="xp-answer-row">
            <p className="answer-line">{protectionWords(data.protected?.players ?? null, config.data?.settings)}</p>
            <Link className="button" to={gamePath(game, 'config')} onClick={() => storeSet(`avn-config-tab-${game.id}`, 'settings')}>Protection settings</Link>
          </div>
          {data.audiences.length ? (
            <section className="panel">
              <div className="table-wrap"><table className="xp-table xp-stack">
                <thead><tr><th>Name</th><th>Rules</th>{counted ? <th className="num" title="Players seen in the last 30 days who match. Device rules are checked when the game asks, so those audiences have no count.">Players</th> : null}{used ? <th>Used by</th> : null}</tr></thead>
                <tbody>{data.audiences.map((audience) => {
                  const users = [audience.used_by_overrides ? 'overrides' : '', ...audience.used_by_tests].filter(Boolean);
                  return (
                    <tr key={audience.id}>
                      <td><button type="button" className="link-button xp-name" title={audience.description || undefined} onClick={() => setEditing(audience)}>{audience.name}</button>{audience.protected ? <> <Tag kind="warn">Protected</Tag></> : null}</td>
                      <td className="xp-detail" data-label="Rules" title={rulesSummary(audience.rules)}>{rulesSummary(audience.rules)}</td>
                      {counted ? <td className="num" data-label="Players" title={audience.computed_at ? `Counted ${whenText(audience.computed_at)}` : undefined}>{audience.members != null ? number(audience.members) : <span title={audience.behaviour ? 'Being counted' : 'Device rules are checked when the game asks'}>—</span>}</td> : null}
                      {used ? <td className="xp-detail" data-label="Used by" title={users.join(', ')}>{users.length ? users.join(', ') : '—'}</td> : null}
                    </tr>
                  );
                })}</tbody>
              </table></div>
            </section>
          ) : <Empty title="No audiences yet" action={<Button icon="plus" onClick={() => setEditing(null)}>New audience</Button>}>Make one to target an override or a test.</Empty>}
        </>
        );
      }}</Region>
      <AudienceEditor game={game} open={editing !== undefined} audience={editing ?? null} lead={lead} onClose={() => setEditing(undefined)} />
    </>
  );
}
