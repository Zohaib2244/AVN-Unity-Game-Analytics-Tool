// One audience in a drawer: its name, then the rules the game's request answers (device) and the ones the
// worker works out from history (behaviour), with the size preview as a sentence above Save.
import { useEffect, useState, type ReactElement } from 'react';
import { Button, Drawer } from '@avn/ui';
import { errorMessage, useRead, write } from '@/api';
import { RuleList } from '@/components/EventRule';
import { ConfirmDialog, useNotify } from '@/components/feedback';
import { Field, FormError } from '@/components/forms';
import { Pick } from '@/components/Pick';
import type { Catalog, Game } from '@/lib/types';
import { serverMessage, type AudienceEventRule } from '../experiments/model';
import { LEAD_ONLY, audiencesPath, catalogPath, useDebounced } from '../experiments/parts';
import type { Audience, AudiencePreview } from '../experiments/types';
import { draftFromRules, previewWords, rulesFromDraft, type AudienceDraft, type RangeText } from './model';

function Range({ id, label, value, onChange, disabled }: { id: string; label: string; value: RangeText; onChange: (next: RangeText) => void; disabled?: boolean }): ReactElement {
  return (
    <fieldset className="xp-range" disabled={disabled}><legend>{label}</legend>
      <input id={`${id}-min`} aria-label={`${label}, at least`} inputMode="decimal" placeholder="at least" value={value.min} onChange={(event) => onChange({ ...value, min: event.target.value })} />
      <input id={`${id}-max`} aria-label={`${label}, at most`} inputMode="decimal" placeholder="at most" value={value.max} onChange={(event) => onChange({ ...value, max: event.target.value })} />
    </fieldset>
  );
}

const blankRule = (): AudienceEventRule => ({ event: '', param: '', op: 'eq', value: '', does: 'did' });

export function AudienceEditor({ game, open, audience, lead, onClose }: { game: Game; open: boolean; audience: Audience | null; lead: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [isProtected, setProtected] = useState(false);
  const [draft, setDraft] = useState<AudienceDraft>(() => draftFromRules());
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  useEffect(() => {
    if (!open) return;
    setName(audience?.name ?? ''); setDescription(audience?.description ?? ''); setProtected(audience?.protected ?? false);
    setDraft(draftFromRules(audience?.rules)); setError('');
  }, [open, audience]);
  const set = (patch: Partial<AudienceDraft>) => setDraft((current) => ({ ...current, ...patch }));
  const toggle = <T extends string>(list: T[], item: T, on: boolean): T[] => (on ? [...list, item] : list.filter((value) => value !== item));

  const inUse = !!audience && (audience.used_by_overrides || audience.used_by_tests.length > 0);
  const locked = !lead && (inUse || !!audience?.protected);
  const { rules, error: ruleError } = rulesFromDraft(draft);
  const settled = useDebounced(ruleError ? null : rules);
  const preview = useRead<AudiencePreview>(open && settled ? `${audiencesPath(game)}/preview` : null, { body: { rules: settled } });
  const catalog = useRead<Catalog>(open ? catalogPath(game) : null);

  const save = async () => {
    if (!name.trim()) { setError('Give the audience a name.'); return; }
    if (ruleError) { setError(ruleError); return; }
    setBusy(true); setError('');
    try {
      await write(audience ? `${audiencesPath(game)}/${audience.id}` : audiencesPath(game), { method: audience ? 'PUT' : 'POST', body: JSON.stringify({ name: name.trim(), description, rules, protected: isProtected }) });
      toast(inUse ? 'Audience saved. Players get the change at once.' : 'Audience saved.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const sentence = ruleError ? ruleError : preview.data ? previewWords(preview.data) : preview.isError ? errorMessage(preview.error) : 'Counting players…';

  return (
    <>
      <Drawer open={open} onClose={() => { if (!busy) onClose(); }} title={audience ? audience.name : 'New audience'}
        footer={<div className="xp-drawer-foot">
          <p className="xp-preview" role="status" aria-live="polite">{sentence}</p>
          <div className="xp-drawer-actions">
            {audience && lead && !inUse ? <Button variant="danger-o" onClick={() => setDeleting(true)}>Delete</Button> : <span />}
            {locked ? <span className="muted small">{inUse ? 'In use. ' : ''}{LEAD_ONLY.replace('does this', 'changes it')}</span>
              : <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save audience</Button>}
          </div>
        </div>}>
        <form className="xp-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <fieldset className="xp-plain" disabled={locked}>
            <Field label="Name" htmlFor="aud-name"><input id="aud-name" maxLength={120} value={name} onChange={(event) => setName(event.target.value)} /></Field>
            <Field label="Description" htmlFor="aud-description"><input id="aud-description" maxLength={2000} value={description} onChange={(event) => setDescription(event.target.value)} /></Field>
            <label className="xp-check" title={lead ? undefined : LEAD_ONLY}><input type="checkbox" checked={isProtected} disabled={!lead} onChange={(event) => setProtected(event.target.checked)} /> Protected: no test may enrol these players</label>

            <fieldset className="xp-fieldset"><legend>From the device</legend>
              <div className="xp-checks" role="group" aria-label="Platforms"><span className="xp-group-label">Platforms</span>{(['android', 'ios'] as const).map((platform) => <label key={platform} className="xp-check"><input type="checkbox" checked={draft.platforms.includes(platform)} onChange={(event) => set({ platforms: toggle(draft.platforms, platform, event.target.checked) })} /> {platform === 'ios' ? 'iOS' : 'Android'}</label>)}</div>
              <Field label="Countries" htmlFor="aud-countries"><input id="aud-countries" placeholder="US, GB" value={draft.countries} onChange={(event) => set({ countries: event.target.value })} /></Field>
              <div className="xp-pair">
                <Field label="From version" htmlFor="aud-min-version"><input id="aud-min-version" value={draft.minVersion} onChange={(event) => set({ minVersion: event.target.value })} /></Field>
                <Field label="Up to version" htmlFor="aud-max-version"><input id="aud-max-version" value={draft.maxVersion} onChange={(event) => set({ maxVersion: event.target.value })} /></Field>
              </div>
              <div className="xp-checks" role="group" aria-label="Device tier"><span className="xp-group-label">Device tier</span>{(['low', 'mid', 'high'] as const).map((tier) => <label key={tier} className="xp-check"><input type="checkbox" checked={draft.tiers.includes(tier)} onChange={(event) => set({ tiers: toggle(draft.tiers, tier, event.target.checked) })} /> {tier}</label>)}</div>
              <Range id="aud-ram" label="RAM (MB)" value={draft.ram} onChange={(ram) => set({ ram })} />
              <Range id="aud-installed" label="Days since install" value={draft.installed} onChange={(installed) => set({ installed })} />
              <Field label="Random share (%)" htmlFor="aud-random"><input id="aud-random" inputMode="decimal" value={draft.random} onChange={(event) => set({ random: event.target.value })} /></Field>
            </fieldset>

            <fieldset className="xp-fieldset"><legend>From their history</legend>
              <div className="xp-pair">
                <Field label="Payer"><Pick<AudienceDraft['payer']> plain label="Payer" field="payer" value={draft.payer} options={[{ value: '', label: 'Any' }, { value: 'yes', label: 'Payers' }, { value: 'no', label: 'Non-payers' }]} onChange={(payer) => set({ payer })} /></Field>
                <Field label="Install"><Pick<AudienceDraft['organic']> plain label="Install" field="organic" value={draft.organic} options={[{ value: '', label: 'Any' }, { value: 'yes', label: 'Organic' }, { value: 'no', label: 'Paid' }]} onChange={(organic) => set({ organic })} /></Field>
              </div>
              <Range id="aud-revenue" label="Revenue earned (USD)" value={draft.revenue} onChange={(revenue) => set({ revenue })} />
              <Range id="aud-level" label="Highest level completed" value={draft.level} onChange={(level) => set({ level })} />
              <Range id="aud-active" label="Days played" value={draft.active} onChange={(active) => set({ active })} />
              <Range id="aud-seen" label="Days since last seen" value={draft.seen} onChange={(seen) => set({ seen })} />
              <Field label="Media sources" htmlFor="aud-sources"><input id="aud-sources" placeholder="googleadwords_int, unityads_int" value={draft.sources} onChange={(event) => set({ sources: event.target.value })} /></Field>
              <Field label="Campaigns" htmlFor="aud-campaigns"><input id="aud-campaigns" value={draft.campaigns} onChange={(event) => set({ campaigns: event.target.value })} /></Field>
              <div className="xp-events"><span className="xp-group-label">Events in the last 30 days</span>
                <RuleList<AudienceEventRule> rules={draft.events} catalog={catalog.data ?? { events: [] }} blank={blankRule} onChange={(events) => set({ events })} addLabel="Add event rule" empty=""
                  before={(rule, _index, update) => <select className="rule-op" aria-label="Did or didn’t" value={rule.does} onChange={(event) => update({ does: event.target.value as AudienceEventRule['does'] })}><option value="did">Sent</option><option value="didnt">Never sent</option></select>} />
              </div>
            </fieldset>
            {error ? <FormError error={error} /> : null}
          </fieldset>
          <button type="submit" hidden />
        </form>
      </Drawer>
      <ConfirmDialog open={deleting} onClose={() => setDeleting(false)} title={`Delete ${audience?.name ?? ''}?`} label="Delete audience" danger
        message="Nothing uses it now. Its saved members are removed."
        onConfirm={async () => {
          try { await write(`${audiencesPath(game)}/${audience!.id}`, { method: 'DELETE' }); }
          catch (caught) { throw new Error(serverMessage(errorMessage(caught))); }
          toast('Audience deleted.'); onClose();
        }} />
    </>
  );
}
