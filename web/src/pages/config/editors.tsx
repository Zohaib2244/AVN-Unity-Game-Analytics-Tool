// The Config page's editors: a variable (or a request for one), an override. Each is a drawer that checks
// what it can before saving and shows the server's reason when the server refuses.
import { useEffect, useState, type ReactElement } from 'react';
import { Button, Drawer } from '@avn/ui';
import { errorMessage, write } from '@/api';
import { ConfirmDialog, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Pick } from '@/components/Pick';
import type { Game } from '@/lib/types';
import { boundsError, countriesFrom, parseValue, serverMessage, splitList, TYPE_LABELS, valueInput } from '../experiments/model';
import { LEAD_ONLY, ValueField, configPath } from '../experiments/parts';
import type { Audience, Override, VarType, Variable, VariableSpec } from '../experiments/types';

const KEY = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
const TYPES = Object.keys(TYPE_LABELS) as VarType[];

type SpecDraft = { key: string; type: VarType; value: string; min: string; max: string; allowed: string; live: boolean; description: string; where: string; why: string };
const draftOf = (variable: Variable | null): SpecDraft => ({
  key: variable?.key ?? '', type: variable?.type ?? 'int', value: variable ? valueInput(variable.type, variable.default) : '',
  min: variable?.min != null ? String(variable.min) : '', max: variable?.max != null ? String(variable.max) : '',
  allowed: (variable?.allowed ?? []).map(String).join(', '), live: variable?.live ?? false, description: variable?.description ?? '', where: '', why: '',
});

/** The spec a draft describes, or the first thing wrong with it. */
export function specFrom(draft: SpecDraft): { spec: VariableSpec | null; error: string } {
  if (!KEY.test(draft.key)) return { spec: null, error: 'The key starts with a letter and uses letters, digits and _ (up to 64).' };
  const numeric = draft.type === 'int' || draft.type === 'float';
  const min = numeric && draft.min.trim() !== '' ? Number(draft.min) : null;
  const max = numeric && draft.max.trim() !== '' ? Number(draft.max) : null;
  if ((min !== null && !Number.isFinite(min)) || (max !== null && !Number.isFinite(max))) return { spec: null, error: 'The minimum and maximum are numbers.' };
  if (min !== null && max !== null && min > max) return { spec: null, error: 'The minimum is above the maximum.' };
  let allowed: unknown[] | null = null;
  if (['int', 'float', 'string'].includes(draft.type) && draft.allowed.trim()) {
    allowed = [];
    for (const item of draft.type === 'string' ? draft.allowed.split(',').map((text) => text.trim()).filter(Boolean) : splitList(draft.allowed)) {
      const parsed = parseValue(draft.type, item);
      if (!parsed.ok) return { spec: null, error: `Allowed value “${item}”: ${parsed.error}` };
      allowed.push(parsed.value);
    }
  }
  const parsed = parseValue(draft.type, draft.value);
  if (!parsed.ok) return { spec: null, error: `Default: ${parsed.error}` };
  const outside = boundsError({ type: draft.type, min, max, allowed }, parsed.value);
  if (outside) return { spec: null, error: `Default: ${outside}` };
  return { spec: { key: draft.key, type: draft.type, default: parsed.value, min, max, allowed, live: draft.live, description: draft.description }, error: '' };
}

export function VariableDrawer({ game, open, variable, request = false, lead, onClose }: { game: Game; open: boolean; variable: Variable | null; request?: boolean; lead: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [draft, setDraft] = useState<SpecDraft>(() => draftOf(variable));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [archiving, setArchiving] = useState(false);
  useEffect(() => { if (open) { setDraft(draftOf(variable)); setError(''); } }, [open, variable]);
  const set = (patch: Partial<SpecDraft>) => setDraft((current) => ({ ...current, ...patch }));
  const numeric = draft.type === 'int' || draft.type === 'float';
  const save = async () => {
    const { spec, error: wrong } = specFrom(draft);
    if (!spec) { setError(wrong); return; }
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
      <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title={title}
        footer={<div className="xp-drawer-actions">
          {variable && !request ? (lead ? <Button variant="danger-o" onClick={() => setArchiving(true)}>Archive</Button> : <span className="muted small">{LEAD_ONLY.replace('does this', 'archives variables')}</span>) : <span />}
          <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>{request ? 'Send request' : 'Save variable'}</Button>
        </div>}>
        <form className="xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <Field label="Key" htmlFor="var-key"><input id="var-key" value={draft.key} disabled={!!variable} maxLength={64} spellCheck={false} placeholder="ad_interval" onChange={(event) => set({ key: event.target.value })} /></Field>
          <div className="xp-pair">
            <Field label="Type" htmlFor="var-type"><select id="var-type" value={draft.type} onChange={(event) => set({ type: event.target.value as VarType, value: '' })}>{TYPES.map((type) => <option key={type} value={type}>{TYPE_LABELS[type]}</option>)}</select></Field>
            <Field label="Default" htmlFor="var-default"><ValueField id="var-default" type={draft.type} value={draft.value} onChange={(value) => set({ value })} /></Field>
          </div>
          {numeric ? <div className="xp-pair">
            <Field label="Minimum" htmlFor="var-min"><input id="var-min" inputMode="decimal" value={draft.min} onChange={(event) => set({ min: event.target.value })} /></Field>
            <Field label="Maximum" htmlFor="var-max"><input id="var-max" inputMode="decimal" value={draft.max} onChange={(event) => set({ max: event.target.value })} /></Field>
          </div> : null}
          {['int', 'float', 'string'].includes(draft.type) ? <Field label="Allowed values" htmlFor="var-allowed" help="Comma separated. Leave empty to allow any."><input id="var-allowed" value={draft.allowed} onChange={(event) => set({ allowed: event.target.value })} /></Field> : null}
          <label className="xp-check"><input type="checkbox" checked={draft.live} onChange={(event) => set({ live: event.target.checked })} /> Can change during a session</label>
          <Field label="Description" htmlFor="var-description"><textarea id="var-description" maxLength={2000} value={draft.description} onChange={(event) => set({ description: event.target.value })} /></Field>
          {request ? <>
            <Field label="Where the game uses it" htmlFor="var-where"><textarea id="var-where" maxLength={2000} value={draft.where} onChange={(event) => set({ where: event.target.value })} /></Field>
            <Field label="Why" htmlFor="var-why"><textarea id="var-why" maxLength={2000} value={draft.why} onChange={(event) => set({ why: event.target.value })} /></Field>
          </> : null}
          {error ? <FormError error={error} /> : null}
          <button type="submit" hidden />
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

type OverrideDraft = { key: string; value: string; audience: string; platforms: string[]; countries: string; minVersion: string; maxVersion: string; note: string; enabled: boolean };
const overrideDraft = (override: Override | null, variables: Variable[]): OverrideDraft => {
  const key = override?.key ?? variables[0]?.key ?? '';
  const type = variables.find((item) => item.key === key)?.type ?? 'string';
  return {
    key, value: override ? valueInput(type, override.value) : '', audience: override?.audience_id ?? '', platforms: override?.platforms ?? [],
    countries: (override?.countries ?? []).join(', '), minVersion: override?.min_version ?? '', maxVersion: override?.max_version ?? '', note: override?.note ?? '', enabled: override?.enabled ?? true,
  };
};

export function OverrideDrawer({ game, open, override, variables, audiences, onClose }: { game: Game; open: boolean; override: Override | null; variables: Variable[]; audiences: Audience[]; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [draft, setDraft] = useState<OverrideDraft>(() => overrideDraft(override, variables));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  useEffect(() => { if (open) { setDraft(overrideDraft(override, variables)); setError(''); } }, [open, override, variables]);
  const set = (patch: Partial<OverrideDraft>) => setDraft((current) => ({ ...current, ...patch }));
  const variable = variables.find((item) => item.key === draft.key);
  const save = async () => {
    if (!variable) { setError('Choose a variable.'); return; }
    const parsed = parseValue(variable.type, draft.value);
    if (!parsed.ok) { setError(`Value: ${parsed.error}`); return; }
    const outside = boundsError(variable, parsed.value);
    if (outside) { setError(`Value: ${outside}`); return; }
    const countries = countriesFrom(draft.countries);
    if (countries.error) { setError(countries.error); return; }
    const body = { key: draft.key, value: parsed.value, audience_id: draft.audience || null, platforms: draft.platforms, countries: countries.codes, min_version: draft.minVersion.trim() || null, max_version: draft.maxVersion.trim() || null, note: draft.note, enabled: draft.enabled };
    setBusy(true); setError('');
    try {
      await write(override ? `${configPath(game)}/overrides/${override.id}` : `${configPath(game)}/overrides`, { method: override ? 'PUT' : 'POST', body: JSON.stringify(body) });
      toast('Override saved. Publish to send it.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const togglePlatform = (platform: string, on: boolean) => set({ platforms: on ? [...draft.platforms, platform] : draft.platforms.filter((item) => item !== platform) });
  return (
    <>
      <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title={override ? `Override for ${override.key}` : 'Add override'}
        footer={<div className="xp-drawer-actions">
          {override ? <Button variant="danger-o" onClick={() => setDeleting(true)}>Delete</Button> : <span />}
          <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save override</Button>
        </div>}>
        <form className="xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          {variables.length ? null : <p className="help">Add a variable first.</p>}
          <div className="xp-pair">
            <Field label="Variable"><Pick label="Variable" field="variable" value={draft.key} searchLabel="Search variables" options={variables.map((item) => ({ value: item.key, label: item.key }))} onChange={(key) => set({ key, value: '' })} /></Field>
            <Field label="Value" htmlFor="override-value"><ValueField id="override-value" type={variable?.type ?? 'string'} allowed={variable?.allowed} value={draft.value} onChange={(value) => set({ value })} /></Field>
          </div>
          <fieldset className="xp-fieldset"><legend>Who gets it</legend>
            <Field label="Audience"><Pick label="Audience" field="audience" value={draft.audience} searchLabel="Search audiences" options={[{ value: '', label: 'Any player' }, ...audiences.map((item) => ({ value: item.id, label: item.name }))]} onChange={(audience) => set({ audience })} /></Field>
            <div className="xp-checks" role="group" aria-label="Platforms">{['android', 'ios'].map((platform) => <label key={platform} className="xp-check"><input type="checkbox" checked={draft.platforms.includes(platform)} onChange={(event) => togglePlatform(platform, event.target.checked)} /> {platform === 'ios' ? 'iOS' : 'Android'}</label>)}</div>
            <Field label="Countries" htmlFor="override-countries" help="Two-letter codes. Empty means any."><input id="override-countries" value={draft.countries} placeholder="US, GB" onChange={(event) => set({ countries: event.target.value })} /></Field>
            <div className="xp-pair">
              <Field label="From version" htmlFor="override-min"><input id="override-min" value={draft.minVersion} placeholder="1.4.0" onChange={(event) => set({ minVersion: event.target.value })} /></Field>
              <Field label="Up to version" htmlFor="override-max"><input id="override-max" value={draft.maxVersion} onChange={(event) => set({ maxVersion: event.target.value })} /></Field>
            </div>
          </fieldset>
          <Field label="Note" htmlFor="override-note"><input id="override-note" maxLength={2000} value={draft.note} onChange={(event) => set({ note: event.target.value })} /></Field>
          <label className="xp-check"><input type="checkbox" checked={draft.enabled} onChange={(event) => set({ enabled: event.target.checked })} /> On</label>
          {error ? <FormError error={error} /> : null}
          <button type="submit" hidden />
        </form>
      </Drawer>
      <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} title={`Delete this override for ${override?.key ?? ''}?`} label="Delete override" danger
        message="Its players get the default again after the next publish."
        onConfirm={async () => { await write(`${configPath(game)}/overrides/${override!.id}`, { method: 'DELETE' }); toast('Override deleted. Publish to send it.'); onClose(); }} />
    </>
  );
}
