// The Config page's editors: a variable (or a request for one), an override. Each is a drawer of boxed
// sections that says what has to be filled in, checks what it can before saving and shows the server's
// reason when the server refuses.
import { useEffect, useState, type ReactElement } from 'react';
import { Button } from '@avn/ui';
import { Drawer } from '@/components/Drawer';
import { errorMessage, write } from '@/api';
import { CountryPicker } from '@/components/CountryPicker';
import { ConfirmDialog, useNotify } from '@/components/feedback';
import { PLATFORMS, ValueInput, VersionRange } from '@/components/fields';
import { Field, FormError } from '@/components/forms';
import { Ico } from '@/components/icons';
import { Chips, Conditions, Section, TagsInput, useKept } from '@/components/panels';
import { Pick } from '@/components/Pick';
import type { Game } from '@/lib/types';
import { Switch } from '../experimental/parts';
import { boundsError, parseValue, serverMessage, targetingWords, typeLabel, valueInput, valueText } from '../experiments/model';
import { LEAD_ONLY, configPath } from '../experiments/parts';
import type { Audience, Override, VarType, Variable, VariableSpec } from '../experiments/types';

const KEY = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
/** Enum is text with a fixed set of values: the server and the SDK know it as `string` with `allowed`. */
export type Kind = VarType | 'enum';
const KINDS: ReadonlyArray<{ value: Kind; label: string }> = [
  { value: 'int', label: 'Int' }, { value: 'float', label: 'Float' }, { value: 'bool', label: 'Bool' },
  { value: 'string', label: 'String' }, { value: 'enum', label: 'Enum' }, { value: 'json', label: 'JSON' },
];
const MOMENTS = [{ value: 'launch', label: 'At the next launch' }, { value: 'live', label: 'During a session too' }] as const;

export type SpecDraft = { key: string; kind: Kind; value: string; values: string[]; min: string; max: string; allowed: string[]; live: boolean; description: string; where: string; why: string };
export const draftOf = (variable: Variable | null): SpecDraft => {
  const isEnum = variable?.type === 'string' && !!variable.allowed?.length;
  return {
    key: variable?.key ?? '', kind: isEnum ? 'enum' : variable?.type ?? 'int', value: variable ? valueInput(variable.type, variable.default) : '',
    values: isEnum ? variable.allowed!.map(String) : ['', ''], min: variable?.min != null ? String(variable.min) : '', max: variable?.max != null ? String(variable.max) : '',
    allowed: isEnum ? [] : (variable?.allowed ?? []).map(String), live: variable?.live ?? false, description: variable?.description ?? '', where: '', why: '',
  };
};

/** The spec a draft describes, or the first thing wrong with it. */
export function specFrom(draft: SpecDraft): { spec: VariableSpec | null; error: string } {
  const wrong = (error: string) => ({ spec: null, error });
  if (!KEY.test(draft.key)) return wrong('The key starts with a letter and uses letters, digits and _ (up to 64).');
  const type: VarType = draft.kind === 'enum' ? 'string' : draft.kind;
  const numeric = type === 'int' || type === 'float';
  const min = numeric && draft.min.trim() !== '' ? Number(draft.min) : null;
  const max = numeric && draft.max.trim() !== '' ? Number(draft.max) : null;
  if ((min !== null && !Number.isFinite(min)) || (max !== null && !Number.isFinite(max))) return wrong('The minimum and maximum are numbers.');
  if (min !== null && max !== null && min > max) return wrong('The minimum is above the maximum.');
  let allowed: unknown[] | null = null;
  if (draft.kind === 'enum') {
    const values = draft.values.map((item) => item.trim()).filter(Boolean);
    if (!values.length) return wrong('Add at least one value to the Enum.');
    if (new Set(values).size !== values.length) return wrong('Each Enum value is listed once.');
    if (!values.includes(draft.value.trim())) return wrong('Choose which value is the default.');
    allowed = values;
  } else if (numeric && draft.allowed.length) {
    allowed = [];
    for (const item of draft.allowed) {
      const parsed = parseValue(type, item);
      if (!parsed.ok) return wrong(`Allowed value “${item}”: ${parsed.error}`);
      allowed.push(parsed.value);
    }
  }
  const parsed = parseValue(type, draft.kind === 'enum' ? draft.value.trim() : draft.value);
  if (!parsed.ok) return wrong(`Default: ${parsed.error}`);
  const outside = boundsError({ type, min, max, allowed }, parsed.value);
  if (outside) return wrong(`Default: ${outside}`);
  return { spec: { key: draft.key, type, default: parsed.value, min, max, allowed, live: draft.live, description: draft.description }, error: '' };
}

/** An Enum's values, one per row, with the one the game gets unless an override says otherwise. */
function EnumValues({ values, chosen, onChange }: { values: string[]; chosen: string; onChange: (values: string[], chosen: string) => void }): ReactElement {
  const rename = (index: number, next: string) => onChange(values.map((item, at) => (at === index ? next : item)), values[index] === chosen && chosen ? next : chosen);
  return (
    <div className="enum-values" role="group" aria-label="Enum values">
      <div className="enum-head"><span>Value</span><span>Default</span></div>
      {values.map((item, index) => (
        <div key={index} className="enum-row">
          <input aria-label={`Value ${index + 1}`} value={item} maxLength={1024} spellCheck={false} placeholder={['easy', 'normal', 'hard'][index] ?? ''} onChange={(event) => rename(index, event.target.value)}
            onKeyDown={(event) => {
              if (event.key !== 'Enter') return;
              event.preventDefault();
              if (!item.trim() || values.length >= 50) return;
              const rows = event.currentTarget.closest('.enum-values')!;
              if (index === values.length - 1) onChange([...values, ''], chosen);
              requestAnimationFrame(() => rows.querySelectorAll<HTMLInputElement>('.enum-row input:not([type="radio"])')[index + 1]?.focus());
            }} />
          <input type="radio" name="enum-default" aria-label={`Default: ${item || `value ${index + 1}`}`} disabled={!item.trim()} checked={!!item && item === chosen} onChange={() => onChange(values, item)} />
          <button type="button" className="condition-remove" aria-label={`Remove ${item || `value ${index + 1}`}`} disabled={values.length === 1}
            onClick={() => onChange(values.filter((_, at) => at !== index), item === chosen ? '' : chosen)}><Ico name="close" size={12} /></button>
        </div>
      ))}
      <button type="button" className="btn condition-add" disabled={values.length >= 50} onClick={() => onChange([...values, ''], chosen)}><Ico name="plus" size={13} /> Add value</button>
    </div>
  );
}

export function VariableDrawer({ game, open: isOpen, variable: target, request: asRequest = false, lead, onClose }: { game: Game; open: boolean; variable: Variable | null; request?: boolean; lead: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const variable = useKept(target, isOpen);
  const request = useKept(asRequest, isOpen);
  const [draft, setDraft] = useState<SpecDraft>(() => draftOf(target));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const [opened, setOpened] = useState(0);
  useEffect(() => { if (isOpen) { setDraft(draftOf(target)); setError(''); setOpened((count) => count + 1); } }, [isOpen, target?.key]);
  const set = (patch: Partial<SpecDraft>) => { setDraft((current) => ({ ...current, ...patch })); setError(''); };
  const numeric = draft.kind === 'int' || draft.kind === 'float';
  const limits = [draft.min && `min ${draft.min}`, draft.max && `max ${draft.max}`, draft.allowed.length && `${draft.allowed.length} allowed`].filter(Boolean).join(', ');
  const save = async () => {
    const { spec, error: wrong } = specFrom(draft);
    if (!spec) { setError(wrong); return; }
    if (!draft.description.trim() && !variable?.description && !request) { setError('Say what this variable changes in the game.'); return; }
    if (request && (!draft.where.trim() || !draft.why.trim())) { setError('Say where the game would use it and why it is needed.'); return; }
    setBusy(true); setError('');
    try {
      if (request) {
        await write(`${configPath(game)}/requests`, { method: 'POST', body: JSON.stringify({ ...spec, where_used: draft.where, why: draft.why }) });
        toast(`Variable ${spec.key} requested.`);
      } else {
        await write(`${configPath(game)}/variables/${encodeURIComponent(spec.key)}`, { method: 'PUT', body: JSON.stringify(spec) });
        toast(`Variable ${spec.key} saved. Publish to send it.`);
      }
      onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const title = request ? 'Request a variable' : variable ? variable.key : 'Add variable';
  return (
    <>
      <Drawer open={isOpen} onClose={() => { if (!busy) onClose(); }} title={title}
        footer={<div className="xp-drawer-foot">
          {error ? <FormError error={error} /> : null}
          <div className="xp-drawer-actions">
            {variable && !request ? (lead ? <Button variant="danger-o" onClick={() => setArchiving(true)}>Archive</Button> : <span className="muted small">{LEAD_ONLY.replace('does this', 'archives variables')}</span>) : <span />}
            <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>{request ? 'Send request' : 'Save variable'}</Button>
          </div>
        </div>}>
        <form key={opened} className="panel-form" onSubmit={(event) => event.preventDefault()}>
          <Section title="Name and type" need="required">
            <Field label="Key" htmlFor="var-key"><input id="var-key" className="mono" value={draft.key} disabled={!!variable} maxLength={64} spellCheck={false} placeholder="ad_interval" onChange={(event) => set({ key: event.target.value })} /></Field>
            <Field label="Type"><Chips<Kind> single label="Type" options={KINDS} selected={[draft.kind]} onChange={([kind]) => { if (kind && kind !== draft.kind) set({ kind, value: '' }); }} /></Field>
          </Section>
          <Section title="Value" need="required">
            {draft.kind === 'enum'
              ? <EnumValues values={draft.values} chosen={draft.value} onChange={(values, value) => set({ values, value })} />
              : <Field label="Default" htmlFor="var-default"><ValueInput id="var-default" label="Default" type={draft.kind} value={draft.value} onChange={(value) => set({ value })} /></Field>}
            <Field label="A change reaches players"><Chips single label="A change reaches players" options={MOMENTS} selected={[draft.live ? 'live' : 'launch']} onChange={([moment]) => set({ live: moment === 'live' })} /></Field>
          </Section>
          {numeric ? (
            <Section title="Limits" need="optional" fold summary={limits} startOpen={!!limits}>
              <div className="between">
                <input id="var-min" aria-label="Minimum" inputMode="decimal" placeholder="Minimum" value={draft.min} onChange={(event) => set({ min: event.target.value })} />
                <span aria-hidden="true">to</span>
                <input id="var-max" aria-label="Maximum" inputMode="decimal" placeholder="Maximum" value={draft.max} onChange={(event) => set({ max: event.target.value })} />
              </div>
              <Field label="Only these values" htmlFor="var-allowed"><TagsInput id="var-allowed" value={draft.allowed} placeholder="Type a number, press Enter" onChange={(allowed) => set({ allowed })} /></Field>
            </Section>
          ) : null}
          <Section title="Description" need={variable?.description ? 'optional' : 'required'}>
            <textarea id="var-description" aria-label="Description" maxLength={2000} placeholder="What this changes in the game" value={draft.description} onChange={(event) => set({ description: event.target.value })} />
          </Section>
          {request ? (
            <Section title="For the developer" need="required">
              <Field label="Where the game uses it" htmlFor="var-where"><textarea id="var-where" maxLength={2000} value={draft.where} onChange={(event) => set({ where: event.target.value })} /></Field>
              <Field label="Why" htmlFor="var-why"><textarea id="var-why" maxLength={2000} value={draft.why} onChange={(event) => set({ why: event.target.value })} /></Field>
            </Section>
          ) : null}
        </form>
      </Drawer>
      <ConfirmDialog open={archiving} onClose={() => setArchiving(false)} title={`Archive ${variable?.key ?? ''}?`} label="Archive variable" danger
        message="Games stop getting a value for it after the next publish and use their built-in default."
        onConfirm={async () => {
          try { await write(`${configPath(game)}/variables/${encodeURIComponent(variable!.key)}`, { method: 'DELETE' }); }
          catch (caught) { throw new Error(serverMessage(errorMessage(caught))); }
          toast(`Variable ${variable!.key} archived. Publish to send it.`); onClose();
        }} />
    </>
  );
}

type WhoId = 'audience' | 'platforms' | 'countries' | 'version';
const WHO = [
  { id: 'audience', label: 'Audience', group: 'Who' }, { id: 'platforms', label: 'Platform', group: 'Who' },
  { id: 'countries', label: 'Country', group: 'Who' }, { id: 'version', label: 'App version', group: 'Who' },
] as const;
const WHO_NAMES: Record<WhoId, string> = { audience: 'Audience', platforms: 'Platform', countries: 'Country', version: 'App version' };

type OverrideDraft = { key: string; value: string; audience: string; platforms: string[]; countries: string[]; minVersion: string; maxVersion: string; note: string; enabled: boolean };
const overrideDraft = (override: Override | null, variables: Variable[], presetKey?: string): OverrideDraft => {
  const key = override?.key ?? (presetKey && variables.some((item) => item.key === presetKey) ? presetKey : variables[0]?.key) ?? '';
  const type = variables.find((item) => item.key === key)?.type ?? 'string';
  return {
    key, value: override ? valueInput(type, override.value) : '', audience: override?.audience_id ?? '', platforms: override?.platforms ?? [],
    countries: override?.countries ?? [], minVersion: override?.min_version ?? '', maxVersion: override?.max_version ?? '', note: override?.note ?? '', enabled: override?.enabled ?? true,
  };
};
const filledWho = (draft: OverrideDraft): WhoId[] => [
  draft.audience ? 'audience' as const : null, draft.platforms.length ? 'platforms' as const : null,
  draft.countries.length ? 'countries' as const : null, draft.minVersion || draft.maxVersion ? 'version' as const : null,
].filter((item) => item !== null);

export function OverrideDrawer({ game, open: isOpen, override: target, presetKey, variables, audiences, onClose }: { game: Game; open: boolean; override: Override | null; presetKey?: string; variables: Variable[]; audiences: Audience[]; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const override = useKept(target, isOpen);
  const [draft, setDraft] = useState<OverrideDraft>(() => overrideDraft(target, variables, presetKey));
  const [shown, setShown] = useState<WhoId[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  useEffect(() => {
    if (!isOpen) return;
    const next = overrideDraft(target, variables, presetKey);
    setDraft(next); setShown(filledWho(next)); setError('');
  }, [isOpen, target?.id, presetKey]);
  const set = (patch: Partial<OverrideDraft>) => { setDraft((current) => ({ ...current, ...patch })); setError(''); };
  const variable = variables.find((item) => item.key === draft.key);
  const remove = (id: WhoId) => {
    setShown((current) => current.filter((item) => item !== id));
    set(id === 'audience' ? { audience: '' } : id === 'platforms' ? { platforms: [] } : id === 'countries' ? { countries: [] } : { minVersion: '', maxVersion: '' });
  };
  const field = (id: WhoId): ReactElement => {
    if (id === 'audience') return <Pick label="Audience" field="audience" value={draft.audience} searchLabel="Search audiences" options={[{ value: '', label: 'Choose…' }, ...audiences.map((item) => ({ value: item.id, label: item.name }))]} onChange={(audience) => set({ audience })} />;
    if (id === 'platforms') return <Chips label="Platforms" options={PLATFORMS} selected={draft.platforms} onChange={(platforms) => set({ platforms })} />;
    if (id === 'countries') return <CountryPicker game={game} value={draft.countries} onChange={(countries) => set({ countries })} />;
    return <VersionRange id="override-version" min={draft.minVersion} max={draft.maxVersion} onChange={(minVersion, maxVersion) => set({ minVersion, maxVersion })} />;
  };
  const save = async () => {
    if (!variable) { setError('Choose a variable.'); return; }
    const parsed = parseValue(variable.type, draft.value);
    if (!parsed.ok) { setError(`Value: ${parsed.error}`); return; }
    const outside = boundsError(variable, parsed.value);
    if (outside) { setError(`Value: ${outside}`); return; }
    const blank = shown.find((id) => !filledWho(draft).includes(id));
    if (blank) { setError(`Fill in “${WHO_NAMES[blank]}”, or remove it.`); return; }
    const body = { key: draft.key, value: parsed.value, audience_id: draft.audience || null, platforms: draft.platforms, countries: draft.countries, min_version: draft.minVersion.trim() || null, max_version: draft.maxVersion.trim() || null, note: draft.note, enabled: draft.enabled };
    setBusy(true); setError('');
    try {
      await write(override ? `${configPath(game)}/overrides/${override.id}` : `${configPath(game)}/overrides`, { method: override ? 'PUT' : 'POST', body: JSON.stringify(body) });
      toast('Override saved. Publish to send it.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const who = targetingWords({ audience_id: draft.audience || null, platforms: draft.platforms, countries: draft.countries, min_version: draft.minVersion || null, max_version: draft.maxVersion || null }, audiences.find((item) => item.id === draft.audience)?.name);
  const sentence = variable && draft.value.trim() ? `${who} gets ${draft.value.trim()}${who === 'Everyone' ? '' : `; others get ${valueText(variable.default)}`}.` : '';
  return (
    <>
      <Drawer open={isOpen} onClose={() => { if (!busy) onClose(); }} title={override ? `Override for ${override.key}` : 'Add override'}
        footer={<div className="xp-drawer-foot">
          {error ? <FormError error={error} /> : null}
          <p className="xp-preview" role="status" aria-live="polite">{sentence}</p>
          <div className="xp-drawer-actions">
            {override ? <Button variant="danger-o" onClick={() => setDeleting(true)}>Delete</Button> : <span />}
            <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save override</Button>
          </div>
        </div>}>
        <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
          {variables.length ? null : <p className="help">Add a variable first.</p>}
          <Section title="Change" need="required">
            <Field label="Variable"><Pick label="Variable" field="variable" value={draft.key} searchLabel="Search variables" options={variables.map((item) => ({ value: item.key, label: item.key }))} onChange={(key) => set({ key, value: '' })} /></Field>
            {variable ? <p className="var-facts">{typeLabel(variable)} · default <b>{valueText(variable.default)}</b></p> : null}
            <Field label="New value" htmlFor="override-value"><ValueInput id="override-value" label="New value" type={variable?.type ?? 'string'} allowed={variable?.allowed} value={draft.value} onChange={(value) => set({ value })} /></Field>
          </Section>
          <Section title="Who gets it" need="optional">
            <Conditions<WhoId> kinds={WHO} active={shown} empty="Everyone" onAdd={(id) => setShown((current) => [...current, id])} onRemove={remove} render={field} />
          </Section>
          <Section title="Note" need="optional">
            <input id="override-note" aria-label="Note" maxLength={2000} value={draft.note} onChange={(event) => set({ note: event.target.value })} />
          </Section>
          <div className="switch-row"><span>Override is in use</span><Switch label="Override is in use" on={draft.enabled} onChange={(enabled) => set({ enabled })} /></div>
        </form>
      </Drawer>
      <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} title={`Delete this override for ${override?.key ?? ''}?`} label="Delete override" danger
        message="Its players get the default again after the next publish."
        onConfirm={async () => { await write(`${configPath(game)}/overrides/${override!.id}`, { method: 'DELETE' }); toast('Override deleted. Publish to send it.'); onClose(); }} />
    </>
  );
}
