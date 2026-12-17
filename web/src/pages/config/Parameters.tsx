// Variables as a list of parameters, the way a remote-config console shows them: each row is one variable with
// its default value and the conditional values (overrides) that change it for some players. A row opens to show
// the whole default value (a JSON value in full) and every conditional value with Edit, and to add another.
import { useMemo, useState, type ReactElement } from 'react';
import { Button, Tag } from '@avn/ui';
import { Empty } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { number } from '@/lib/format';
import { valueGlance } from '@/lib/json';
import type { Game } from '@/lib/types';
import { boundsText, targetingWords, typeLabel, valueText } from '../experiments/model';
import { useRoles } from '../experiments/parts';
import type { Audience, ConfigOverview, Override, Variable } from '../experiments/types';
import { ValueMix, type Stats } from './Delivery';
import { OverrideDrawer, VariableDrawer } from './editors';

/** The whole value as text: JSON laid out over lines, anything else as it is. */
export const fullValue = (value: unknown): string => (value !== null && typeof value === 'object' ? JSON.stringify(value, null, 2) : valueText(value));


/** What the list says about one variable's fetches: "—" until the game has reported any, "None" when others were fetched but not this one. */
export function fetchGlance(stats: Stats | undefined, key: string): { text: string; note: string } {
  if (!stats) return { text: '—', note: '' };
  const item = stats.variables.find((row) => row.key === key);
  if (item) return { text: number(item.fetches), note: `${number(item.players)} ${item.players === 1 ? 'player' : 'players'}` };
  return stats.totals.served ? { text: 'Not fetched', note: '' } : { text: '—', note: '' };
}

export function Parameters({ game, data, audiences, slot, inSlot, fetched }: { game: Game; data: ConfigOverview; audiences: Audience[]; slot: HTMLElement | null; inSlot: (slot: HTMLElement | null, node: ReactElement) => ReactElement | null; fetched?: { days: number; stats: Stats } }): ReactElement {
  const { lead } = useRoles();
  const [editing, setEditing] = useState<Variable | null | undefined>(undefined);
  const [rule, setRule] = useState<{ override: Override | null; key: string } | undefined>(undefined);
  const [open, setOpen] = useState<string[]>([]);
  const [search, setSearch] = useState('');
  const names = useMemo(() => Object.fromEntries(audiences.map((item) => [item.id, item.name])), [audiences]);
  const byKey = useMemo(() => {
    const map = new Map<string, Array<{ override: Override; order: number }>>();
    data.overrides.forEach((override, index) => map.set(override.key, [...(map.get(override.key) ?? []), { override, order: index + 1 }]));
    return map;
  }, [data.overrides]);
  const needle = search.trim().toLowerCase();
  const shown = needle ? data.variables.filter((item) => item.key.toLowerCase().includes(needle) || item.description.toLowerCase().includes(needle)) : data.variables;
  const toggle = (key: string) => setOpen((keys) => (keys.includes(key) ? keys.filter((item) => item !== key) : [...keys, key]));
  const builds = data.builds;
  const buildName = (build: ConfigOverview['builds'][number]) => [build.platform === 'ios' ? 'iOS' : build.platform === 'android' ? 'Android' : build.platform, build.app_version, build.build ? `(${build.build})` : ''].filter(Boolean).join(' ');
  const addButton = <Button variant="primary" icon="plus" onClick={() => setEditing(null)}>Add variable</Button>;

  return (
    <>
      {data.variables.length ? (
        <section className="panel params">
          {inSlot(slot, addButton)}
          <div className="params-bar">
            <div className="params-search"><Ico name="search" size={14} /><input type="search" aria-label="Search variables" placeholder="Search variables" value={search} onChange={(event) => setSearch(event.target.value)} /></div>
            <span className="muted small" role="status">{needle ? `${number(shown.length)} of ${number(data.variables.length)}` : `${number(data.variables.length)} variable${data.variables.length === 1 ? '' : 's'}`}</span>
          </div>
          <div className="params-head" aria-hidden="true"><span>Variable</span><span>Default value</span><span>Conditional values</span><span>Applies</span><span title={`Times the game fetched this variable in the last ${fetched?.days ?? 7} days`}>Fetched, {fetched?.days ?? 7} days</span><span /></div>
          {shown.length ? (
            <ul className="params-list">
              {shown.map((variable) => {
                const rules = byKey.get(variable.key) ?? [];
                const isOpen = open.includes(variable.key);
                const found = builds.filter((build) => build.keys.includes(variable.key));
                const panel = `param-${variable.key}`;
                const glance = fetchGlance(fetched?.stats, variable.key);
                const served = fetched?.stats.variables.find((row) => row.key === variable.key);
                return (
                  <li key={variable.key} className="param" data-open={isOpen ? '' : undefined}>
                    <div className="param-row" onClick={() => toggle(variable.key)}>
                      <div className="param-name">
                        <button type="button" className="param-toggle" aria-expanded={isOpen} aria-controls={panel} aria-label={`${variable.key}: ${isOpen ? 'hide' : 'show'} details`} onClick={(event) => { event.stopPropagation(); toggle(variable.key); }}><Ico name="chevron" size={13} /></button>
                        <span className="param-key"><b className="xp-key">{variable.key}</b><Tag kind="plain">{typeLabel(variable)}</Tag></span>
                        {variable.description ? <span className="param-note muted small">{variable.description}</span> : null}
                      </div>
                      <div className="param-default" data-label="Default value" title={valueText(variable.default)}>{valueGlance(variable.default, 56)}</div>
                      <div className="param-rules" data-label="Conditional values">
                        {rules.length ? rules.slice(0, 2).map(({ override }) => <span key={override.id} className={`param-chip${override.enabled ? '' : ' off'}`} title={`${targetingWords(override, override.audience_id ? names[override.audience_id] : null)}: ${valueText(override.value)}`}>{targetingWords(override, override.audience_id ? names[override.audience_id] : null)}</span>) : <span className="muted">None</span>}
                        {rules.length > 2 ? <span className="param-more">+{rules.length - 2} more</span> : null}
                      </div>
                      <div className="param-applies" data-label="Applies">{variable.live ? 'Live' : 'At launch'}</div>
                      <div className="param-fetched" data-label={`Fetched, ${fetched?.days ?? 7} days`} title={glance.note ? `${glance.text} fetches, ${glance.note}` : undefined}><b>{glance.text}</b>{glance.note ? <small className="muted">{glance.note}</small> : null}</div>
                      <div className="param-actions"><Button size="sm" onClick={(event) => { event.stopPropagation(); setEditing(variable); }}>Edit</Button></div>
                    </div>
                    {isOpen ? (
                      <div id={panel} className="param-body">
                        <section className="param-block" aria-label="Default value">
                          <h4>Default value</h4>
                          <pre className="param-pre">{fullValue(variable.default)}</pre>
                          <p className="small muted">{[boundsText(variable) !== '—' ? `Allowed: ${boundsText(variable)}` : '', builds.length ? (found.length ? `Read by ${found.length} of ${builds.length} builds` : 'No build reads it yet') : ''].filter(Boolean).join(' · ') || 'Players who match no conditional value get this.'}</p>
                          {builds.length && found.length ? <p className="small muted">{found.slice(0, 4).map(buildName).join(', ')}{found.length > 4 ? `, +${found.length - 4} more` : ''}</p> : null}
                        </section>
                        <section className="param-block" aria-label="Conditional values">
                          <h4>Conditional values</h4>
                          {rules.length ? (
                            <ol className="param-rule-list">
                              {rules.map(({ override, order }) => (
                                <li key={override.id} className={override.enabled ? undefined : 'off'}>
                                  <span className="param-order" title="Checked from the top: the first condition that matches a player sets the value">{order}</span>
                                  <span className="param-who">{targetingWords(override, override.audience_id ? names[override.audience_id] : null)}</span>
                                  <span className="param-arrow" aria-hidden="true">→</span>
                                  <code className="param-val" title={valueText(override.value)}>{valueGlance(override.value, 48)}</code>
                                  {override.enabled ? null : <Tag kind="plain">Off</Tag>}
                                  <Button size="sm" onClick={() => setRule({ override, key: variable.key })}>Edit</Button>
                                </li>
                              ))}
                            </ol>
                          ) : <p className="small muted">Everyone gets the default value.</p>}
                          <Button icon="plus" size="sm" onClick={() => setRule({ override: null, key: variable.key })}>Add conditional value</Button>
                        </section>
                        <section className="param-block param-fetch" aria-label="Fetch status">
                          <h4>Values handed out, last {fetched?.days ?? 7} days</h4>
                          {!fetched ? <p className="small muted">Fetch numbers are not available.</p> : served ? (
                            <ValueMix item={served} />
                          ) : <p className="small muted">{fetched.stats.totals.served ? 'No player fetched this variable. No build may read it yet, or nobody has launched since it was published.' : 'The game has not reported any fetches yet.'}</p>}
                        </section>
                      </div>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          ) : <p className="params-none muted">No variable matches “{search.trim()}”.</p>}
          {!builds.length ? <p className="help xp-foot">No build has reported which variables it reads yet.</p> : null}
        </section>
      ) : <Empty title="No variables yet" action={addButton}>Add the values the game should read from here.</Empty>}
      <VariableDrawer game={game} open={editing !== undefined} variable={editing ?? null} lead={lead} onClose={() => setEditing(undefined)} />
      <OverrideDrawer game={game} open={rule !== undefined} override={rule?.override ?? null} presetKey={rule?.key} variables={data.variables} audiences={audiences} onClose={() => setRule(undefined)} />
    </>
  );
}
