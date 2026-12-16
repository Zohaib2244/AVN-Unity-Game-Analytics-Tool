// The "Player info" view: identity, device, app and location from the player's profile, and an optional
// Wikipedia lookup of the device model (sent only when the button is pressed).
import { useEffect, useState, type ReactElement } from 'react';
import { read } from '@/api';
import { useNotify } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { analysisDate, countryText, languageText, platformLabel, propertyLabel, type Timezone } from '@/lib/format';
import { gameURL } from '@/lib/games';
import type { DeviceSpecs, Game, GameSnapshot, PlayerStory } from '@/lib/types';

export function playerOperatingSystem(raw: unknown, platform: string | null | undefined): { name: string; version: string; build: string } {
  const value = String(raw || '').trim();
  let match = value.match(/^Android(?: OS)?\s+([^ /]+)(?:\s*\/\s*API-(\d+))?(?:\s*\((.*)\))?$/i);
  if (match) return { name: 'Android', version: [match[1], match[2] && `API ${match[2]}`].filter(Boolean).join(' · '), build: match[3] || '' };
  match = value.match(/^(?:iPhone OS|iOS)\s+([^\s(]+)(?:\s*\((.*)\))?$/i);
  if (match) return { name: 'iOS', version: match[1]!, build: match[2] || '' };
  match = value.match(/^Mac OS X\s+([^\s(]+)(?:\s*\((.*)\))?$/i);
  if (match) return { name: 'macOS', version: match[1]!, build: match[2] || '' };
  return { name: platformLabel(platform || '') || '—', version: value, build: '' };
}

export const playerTimezone = (value: unknown): string => {
  const minutes = Number(value);
  if (!Number.isFinite(minutes)) return value == null ? '' : String(value);
  const sign = minutes < 0 ? '−' : '+';
  return `UTC${sign}${String(Math.floor(Math.abs(minutes) / 60)).padStart(2, '0')}:${String(Math.abs(minutes) % 60).padStart(2, '0')}`;
};

// Names and units for the standard's snapshot parameters; anything else keeps a tidied key.
const SNAPSHOT_LABELS: Record<string, string> = { TIER: 'Game tier', RAM_MB: 'RAM', GPU_MB: 'GPU memory', CPU_CORES: 'CPU cores', QUALITY_LEVEL: 'Quality level', HIGHEST_LEVEL: 'Highest level', HAS_PURCHASED: 'Has purchased', SUB_ACTIVE: 'Subscription active', ADS_REMOVED: 'Ads removed' };
const FLAGS = new Set(['HAS_PURCHASED', 'SUB_ACTIVE', 'ADS_REMOVED']);
const sentence = (text: string): string => { const words = text.replace(/_/g, ' ').toLowerCase(); return words.charAt(0).toUpperCase() + words.slice(1); };

export function snapshotLabel(key: string): string {
  if (SNAPSHOT_LABELS[key]) return SNAPSHOT_LABELS[key]!;
  if (key.startsWith('BALANCE_')) return `${sentence(key.slice(8))} balance`;
  if (key.startsWith('POWERUP_')) return `${sentence(key.slice(8))} owned`;
  return sentence(key);
}

export function snapshotValue(key: string, value: unknown): string {
  if (value == null || value === '') return '';
  const numeric = typeof value === 'number' ? value : Number.NaN;
  if (FLAGS.has(key) && (value === 0 || value === 1 || value === '0' || value === '1')) return String(value) === '1' ? 'Yes' : 'No';
  if (/_MB$/.test(key) && Number.isFinite(numeric)) return `${numeric.toLocaleString()} MB`;
  if (Number.isFinite(numeric)) return numeric.toLocaleString();
  return String(value);
}

/** Rows for one snapshot, the standard's keys in their documented order first. */
export function snapshotRows(snapshot: GameSnapshot | null | undefined): InfoRow[] {
  if (!snapshot) return [];
  const order = Object.keys(SNAPSHOT_LABELS);
  const rank = (key: string) => { const at = order.indexOf(key); return at < 0 ? order.length + (key.startsWith('BALANCE_') ? 0 : key.startsWith('POWERUP_') ? 1 : 2) : at; };
  return Object.entries(snapshot.values)
    .sort(([a], [b]) => rank(a) - rank(b))
    .map(([key, value]) => [snapshotLabel(key), snapshotValue(key, value)] as InfoRow);
}

const CATALOG_LABELS: Record<string, string> = { manufacturer: 'Manufacturer', type: 'Device type', released: 'Released', os: 'Original OS', chipset: 'Chipset', cpu: 'CPU', gpu: 'GPU', ram: 'RAM options', storage: 'Storage options', expandable_storage: 'Expandable storage', display: 'Display', battery: 'Battery', dimensions: 'Dimensions', weight: 'Weight', network: 'Network' };

export function DeviceCatalog({ details, loading }: { details: DeviceSpecs | null; loading?: boolean }): ReactElement | null {
  if (loading) return <div className="device-catalog loading">Looking up this model on Wikipedia…</div>;
  if (!details) return null;
  const rows = Object.entries(CATALOG_LABELS).filter(([key]) => details.specs?.[key]);
  return (
    <section className="device-catalog">
      <div className="device-catalog-head"><div><h3>{details.matched_device || details.requested_model}</h3><p>{details.note || ''}</p></div><a className="text-link" href={details.source_url} target="_blank" rel="noopener noreferrer">Wikipedia source <Ico name="arrow" size={12} /></a></div>
      <dl>{rows.map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{details.specs![key]}</dd></div>)}</dl>
    </section>
  );
}

type InfoRow = [label: string, value: unknown, mono?: boolean];
/** A group of label/value rows; empty values are left out and an empty group is not shown. */
function Group({ title, rows }: { title: string; rows: InfoRow[] }): ReactElement | null {
  const shown = rows.filter(([, value]) => value != null && value !== '');
  return shown.length ? <section><h3>{title}</h3><dl>{shown.map(([label, value, mono]) => <div key={label}><dt>{label}</dt><dd className={mono ? 'mono' : ''}>{String(value)}</dd></div>)}</dl></section> : null;
}

export function PlayerInformation({ game, player, data, timezone }: { game: Game; player: string; data: PlayerStory; timezone: Timezone }): ReactElement {
  const { toastError } = useNotify();
  const [fetched, setFetched] = useState<DeviceSpecs | null>(null);
  const [state, setState] = useState<'idle' | 'loading' | 'done' | 'failed'>('idle');
  useEffect(() => { setFetched(null); setState('idle'); }, [player]);
  const info = data.info || {};
  const profile = info.properties || {};
  const snapshots = info.snapshots || {};
  const os = playerOperatingSystem(profile.os_version, info.platform);
  const screen = profile.screen_width != null && profile.screen_height != null ? `${profile.screen_width} × ${profile.screen_height}` : '';
  const known = new Set(['seq', 'environment', 'session_number', 'device_model', 'device_type', 'os_version', 'language', 'timezone_offset_minutes', 'screen_width', 'screen_height']);
  const updated = info.updated_at ? `Latest information · ${analysisDate(info.updated_at, timezone)}` : 'No profile information collected';
  const fetchDevice = async () => {
    setState('loading');
    try {
      const device = await read<DeviceSpecs>(`${gameURL(game)}/insights/device-specs?${new URLSearchParams({ player })}`);
      setFetched(device); setState('done');
    } catch (error) { toastError(error); setState('failed'); }
  };
  const device = snapshots.device?.values ?? {};
  const fact = (key: string): string => snapshotValue(key, device[key]);
  const tier = fact('TIER');
  // What you want first: the device, then the few facts that describe the player at a glance.
  const hero: Array<[string, string]> = [
    ['Country', info.country ? countryText(info.country) : ''], ['App version', info.app_version ? String(info.app_version) : ''], ['Game tier', tier],
    ['RAM', fact('RAM_MB')], ['Screen', screen], ['Player time zone', playerTimezone(profile.timezone_offset_minutes)],
  ];
  const system = [os.name, os.version].filter(Boolean).join(' ');
  const detailRows: InfoRow[] = [['Type', profile.device_type], ['OS build', os.build, true], ['GPU memory', fact('GPU_MB')], ['CPU cores', fact('CPU_CORES')], ['Quality level', fact('QUALITY_LEVEL')]];
  const appRows: InfoRow[] = [['Language', languageText(profile.language)], ['Platform', platformLabel(info.platform || '')], ['Build', info.build], ['Environment', info.environment], ['Latest session', profile.session_number]];
  const other = Object.entries(profile).filter(([key]) => !known.has(key)).map(([key, value]) => [propertyLabel(key), value] as InfoRow);
  const identifiers: InfoRow[] = [['User ID', info.user_id, true], ['Install ID', info.device_id, true], ...other];
  return (
    <section className="panel player-information">
      <div className="panel-header">
        <div><h2>Player information</h2><p>{updated}</p></div>
        {profile.device_model ? <button type="button" className="button ghost small-button" title="Sends the device model to Wikipedia, only when pressed" disabled={state === 'loading' || state === 'done'} onClick={fetchDevice}>{state === 'idle' ? <><Ico name="search" size={14} /> Look up this device</> : state === 'loading' ? 'Looking up…' : state === 'done' ? 'Looked up' : 'Try the lookup again'}</button> : null}
      </div>
      <div className="info-hero">
        <div className="info-device"><strong>{String(profile.device_model || 'Unknown device')}</strong><span>{system || '—'}</span></div>
        <ul className="info-facts">{hero.filter(([, value]) => value).map(([label, value]) => <li key={label}><span>{label}</span><b>{value}</b></li>)}</ul>
      </div>
      <div className="player-information-grid">
        <Group title="More about the device" rows={detailRows} />
        <Group title="App and session" rows={appRows} />
      </div>
      <details className="info-more">
        <summary>Identifiers and other collected properties <span className="muted">{identifiers.filter(([, value]) => value != null && value !== '').length} items</span></summary>
        <dl>{identifiers.filter(([, value]) => value != null && value !== '').map(([label, value, mono]) => <div key={label}><dt>{label}</dt><dd className={mono ? 'mono' : ''}>{String(value)}</dd></div>)}</dl>
      </details>
      <div id="device-specs-result"><DeviceCatalog details={fetched} loading={state === 'loading'} /></div>
    </section>
  );
}
