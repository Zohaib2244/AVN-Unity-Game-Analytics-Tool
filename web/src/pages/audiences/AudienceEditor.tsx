// One audience in a drawer: its name, then only the conditions that were added, each in its own box.
// The size preview is a sentence above Save.
import { useEffect, useState, type ReactElement } from 'react';
import { Button } from '@avn/ui';
import { Drawer } from '@/components/Drawer';
import { errorMessage, useRead, write } from '@/api';
import { CountryPicker } from '@/components/CountryPicker';
import { RuleList } from '@/components/EventRule';
import { ConfirmDialog, useNotify } from '@/components/feedback';
import { PLATFORMS, VersionRange } from '@/components/fields';
import { FormError } from '@/components/forms';
import { Chips, Conditions, Section, TagsInput, useKept } from '@/components/panels';
import type { Catalog, Game } from '@/lib/types';
import { Switch } from '../experimental/parts';
import { serverMessage, type AudienceEventRule } from '../experiments/model';
import { LEAD_ONLY, audiencesPath, catalogPath, useDebounced } from '../experiments/parts';
import type { Audience, AudiencePreview } from '../experiments/types';
import { CONDITIONS, draftFromRules, isFilled, previewWords, rulesFromDraft, without, type AudienceDraft, type ConditionId, type RangeText } from './model';

const blankRule = (): AudienceEventRule => ({ event: '', param: '', op: 'eq', value: '', does: 'did', min_count: 1, days: 30 });
const TIERS = [{ value: 'low', label: 'Low-end' }, { value: 'mid', label: 'Mid' }, { value: 'high', label: 'High-end' }] as const;
const PAYERS = [{ value: 'yes', label: 'Has paid' }, { value: 'no', label: 'Never paid' }] as const;
const INSTALLS = [{ value: 'yes', label: 'Organic' }, { value: 'no', label: 'Paid' }] as const;

function Between({ id, label, value, onChange }: { id: string; label: string; value: RangeText; onChange: (next: RangeText) => void }): ReactElement {
  return (
    <div className="between">
      <input id={`${id}-min`} aria-label={`${label}, at least`} inputMode="decimal" placeholder="At least" value={value.min} onChange={(event) => onChange({ ...value, min: event.target.value })} />
      <span aria-hidden="true">to</span>
      <input id={`${id}-max`} aria-label={`${label}, at most`} inputMode="decimal" placeholder="At most" value={value.max} onChange={(event) => onChange({ ...value, max: event.target.value })} />
    </div>
  );
}

export function AudienceEditor({ game, open: isOpen, audience: target, lead, onClose }: { game: Game; open: boolean; audience: Audience | null; lead: boolean; onClose: () => void }): ReactElement {
  const { toast } = useNotify();
  const audience = useKept(target, isOpen);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [isProtected, setProtected] = useState(false);
  const [draft, setDraft] = useState<AudienceDraft>(() => draftFromRules());
  const [shown, setShown] = useState<ConditionId[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  useEffect(() => {
    if (!isOpen) return;
    const next = draftFromRules(target?.rules);
    setName(target?.name ?? ''); setDescription(target?.description ?? ''); setProtected(target?.protected ?? false);
    setDraft(next); setShown(CONDITIONS.map((item) => item.id).filter((id) => isFilled(next, id))); setError('');
  }, [isOpen, target?.id]);
  const set = (patch: Partial<AudienceDraft>) => { setDraft((current) => ({ ...current, ...patch })); setError(''); };

  const inUse = !!audience && (audience.used_by_overrides || audience.used_by_tests.length > 0);
  const locked = !lead && (inUse || !!audience?.protected);
  const { rules, error: ruleError } = rulesFromDraft(draft);
  // The size is counted from what is complete so far: a half-added event is not yet an error to shout about.
  const counted = rulesFromDraft({ ...draft, events: draft.events.filter((rule) => rule.event !== '') });
  const settled = useDebounced(counted.error ? null : counted.rules);
  const preview = useRead<AudiencePreview>(isOpen && settled ? `${audiencesPath(game)}/preview` : null, { body: { rules: settled } });
  const catalog = useRead<Catalog>(isOpen ? catalogPath(game) : null);

  const add = (id: ConditionId) => {
    setShown((current) => [...current, id]);
    if (id === 'events') set({ events: [blankRule()] });
  };
  const remove = (id: ConditionId) => { setShown((current) => current.filter((item) => item !== id)); setDraft((current) => without(current, id)); setError(''); };

  const field = (id: ConditionId): ReactElement => {
    switch (id) {
      case 'platforms': return <Chips label="Platforms" options={PLATFORMS} selected={draft.platforms} onChange={(platforms) => set({ platforms })} />;
      case 'countries': return <CountryPicker game={game} value={draft.countries} disabled={locked} onChange={(countries) => set({ countries })} />;
      case 'version': return <VersionRange id="aud-version" min={draft.minVersion} max={draft.maxVersion} onChange={(minVersion, maxVersion) => set({ minVersion, maxVersion })} />;
      case 'tiers': return <Chips label="Device tier" options={TIERS} selected={draft.tiers} onChange={(tiers) => set({ tiers })} />;
      case 'ram': return <Between id="aud-ram" label="RAM (MB)" value={draft.ram} onChange={(ram) => set({ ram })} />;
      case 'installed': return <Between id="aud-installed" label="Days since install" value={draft.installed} onChange={(installed) => set({ installed })} />;
      case 'organic': return <Chips single label="Install" options={INSTALLS} selected={draft.organic ? [draft.organic] : []} onChange={([organic]) => set({ organic: organic ?? '' })} />;
      case 'sources': return <TagsInput id="aud-sources" value={draft.sources} disabled={locked} placeholder="Type a source, press Enter" onChange={(sources) => set({ sources })} />;
      case 'campaigns': return <TagsInput id="aud-campaigns" value={draft.campaigns} disabled={locked} placeholder="Type a campaign, press Enter" onChange={(campaigns) => set({ campaigns })} />;
      case 'payer': return <Chips single label="Payer" options={PAYERS} selected={draft.payer ? [draft.payer] : []} onChange={([payer]) => set({ payer: payer ?? '' })} />;
      case 'revenue': return <Between id="aud-revenue" label="Revenue earned (USD)" value={draft.revenue} onChange={(revenue) => set({ revenue })} />;
      case 'level': return <Between id="aud-level" label="Highest level completed" value={draft.level} onChange={(level) => set({ level })} />;
      case 'active': return <Between id="aud-active" label="Days played" value={draft.active} onChange={(active) => set({ active })} />;
      case 'seen': return <Between id="aud-seen" label="Days since last seen" value={draft.seen} onChange={(seen) => set({ seen })} />;
      case 'events': return (
        <RuleList<AudienceEventRule> rules={draft.events} catalog={catalog.data ?? { events: [] }} blank={blankRule} onChange={(events) => set({ events })} addLabel="Add event" empty=""
          before={(rule, _index, update) => <select className="rule-op" aria-label="Did or didn’t" value={rule.does} onChange={(event) => update({ does: event.target.value as AudienceEventRule['does'] })}><option value="did">Did</option><option value="didnt">Didn’t</option></select>}
          after={(rule, _index, update) => <div className="aud-event-window">
            <label>{rule.does === 'did' ? 'at least' : 'fewer than'} <input aria-label={rule.does === 'did' ? 'At least this many times' : 'Fewer than this many times'} type="number" min={1} max={1000000} value={rule.min_count} onChange={(event) => update({ min_count: Number(event.target.value) })} /> times</label>
            <label>in the last <input aria-label="Event look-back days" type="number" min={1} max={30} value={rule.days} onChange={(event) => update({ days: Number(event.target.value) })} /> days</label>
          </div>}
          needTags allowedOps={['eq', 'ne', 'contains', 'gt', 'gte', 'lt', 'lte']}
          opLabels={{ eq: 'is', ne: 'is not', contains: 'contains', gt: 'is more than', gte: 'is at least', lt: 'is less than', lte: 'is at most' }} />
      );
      case 'random': return <span className="suffixed"><input id="aud-random" aria-label="Random share" inputMode="decimal" placeholder="10" value={draft.random} onChange={(event) => set({ random: event.target.value })} />% of the players who match</span>;
    }
  };

  const save = async () => {
    if (!name.trim()) { setError('Give the audience a name.'); return; }
    if (!description.trim() && (!audience || audience.description)) { setError('Say what this audience is for.'); return; }
    if (ruleError) { setError(ruleError); return; }
    const blank = shown.find((id) => !isFilled(draft, id));
    if (blank) { setError(`Fill in “${CONDITIONS.find((item) => item.id === blank)!.label}”, or remove it.`); return; }
    setBusy(true); setError('');
    try {
      await write(audience ? `${audiencesPath(game)}/${audience.id}` : audiencesPath(game), { method: audience ? 'PUT' : 'POST', body: JSON.stringify({ name: name.trim(), description, rules, protected: isProtected }) });
      toast(inUse ? 'Audience saved. Players get the change at once.' : 'Audience saved.'); onClose();
    } catch (caught) { setError(serverMessage(errorMessage(caught))); }
    finally { setBusy(false); }
  };
  const sentence = counted.error ? counted.error : preview.data ? previewWords(preview.data) : preview.isError ? errorMessage(preview.error) : 'Counting players…';

  return (
    <>
      <Drawer open={isOpen} onClose={() => { if (!busy) onClose(); }} title={audience ? audience.name : 'New audience'}
        footer={<div className="xp-drawer-foot">
          {error ? <FormError error={error} /> : null}
          <p className="xp-preview" role="status" aria-live="polite">{sentence}</p>
          <div className="xp-drawer-actions">
            {audience && lead && !inUse ? <Button variant="danger-o" onClick={() => setDeleting(true)}>Delete</Button> : <span />}
            {locked ? <span className="muted small">{inUse ? 'In use. ' : ''}{LEAD_ONLY.replace('does this', 'changes it')}</span>
              : <Button variant="primary" loading={busy} loadingLabel="Saving…" onClick={() => void save()}>Save audience</Button>}
          </div>
        </div>}>
        <form className="panel-form" onSubmit={(event) => event.preventDefault()}>
          <fieldset className="xp-plain" disabled={locked}>
            <Section title="Name" need="required">
              <input id="aud-name" aria-label="Name" maxLength={120} placeholder="New players in India" value={name} onChange={(event) => { setName(event.target.value); setError(''); }} />
            </Section>
            <Section title="Who is in it" need="optional">
              <Conditions<ConditionId> kinds={CONDITIONS} active={shown} disabled={locked} empty="Everyone" onAdd={add} onRemove={remove} render={field} />
            </Section>
            <Section title="Description" need="required">
              <textarea id="aud-description" aria-label="Description" maxLength={2000} value={description} onChange={(event) => setDescription(event.target.value)} />
            </Section>
            <Section title="Protection" need="optional">
              <div className="switch-row" title={lead ? undefined : LEAD_ONLY}>
                <span>Keep these players out of every test</span>
                <Switch label="Protected" on={isProtected} disabled={!lead || locked} onChange={setProtected} />
              </div>
            </Section>
          </fieldset>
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
