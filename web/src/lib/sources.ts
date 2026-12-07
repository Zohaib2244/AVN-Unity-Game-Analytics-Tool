// Media sources as people read them. AppsFlyer sends IDs (unityads_int, googleadwords_int); the
// owner reads them as the network's name with the ID beside it, and a campaign only means something
// under its media source. Unknown IDs show as sent.

const NAMES: Record<string, string> = {
  unityads_int: 'Unity Ads',
  applovin_int: 'AppLovin',
  googleadwords_int: 'Google Ads',
  mintegral_int: 'Mintegral',
  'Facebook Ads': 'Meta',
  facebook_int: 'Meta',
  ironsource_int: 'ironSource',
  tiktokglobal_int: 'TikTok',
  bytedanceglobal_int: 'TikTok',
  pangle_int: 'Pangle',
  vungle_int: 'Liftoff (Vungle)',
  liftoff_int: 'Liftoff',
  moloco_int: 'Moloco',
  snapchat_int: 'Snapchat',
  apple_search_ads: 'Apple Search Ads',
  inmobi_int: 'InMobi',
  chartboosts2s_int: 'Chartboost',
  digitalturbine_int: 'Digital Turbine',
  adcolony_int: 'AdColony',
  kwai_int: 'Kwai',
  bigoads_int: 'Bigo Ads',
};

/** The network's name for a media source ID, or the ID itself when it isn't a known network. */
export const sourceName = (id: string | null | undefined): string => (id ? NAMES[id] ?? NAMES[id.toLowerCase()] ?? id : '');

/** The ID to show beside the name, or '' when the name already is the ID. */
export const sourceId = (id: string | null | undefined): string => (id && sourceName(id) !== id ? id : '');

/** "Unity Ads › D7 WW": a campaign with its media source, for one-line places. */
export const campaignText = (source: string | null | undefined, campaign: string | null | undefined): string => {
  const name = sourceName(source);
  if (!campaign || campaign === source) return name || campaign || '';
  return name ? `${name} › ${campaign}` : campaign;
};

type Counted = { value: string; players: number };
type Choice = { value: string; label: string; count: string; hint?: string };

/** Campaign choices listed under their media source: sorted by source, each hinting its source. */
export function campaignChoices(items: Counted[], sources: Record<string, string> | undefined, count: (players: number) => string): Choice[] {
  const of = (value: string) => sourceName(sources?.[value]);
  return [...items]
    .sort((a, b) => of(a.value).localeCompare(of(b.value)) || b.players - a.players)
    .map((item) => ({ value: item.value, label: item.value, count: count(item.players), hint: of(item.value) || undefined }));
}

/** Media-source choices by the network's name, with the ID as the hint. */
export const sourceChoices = (items: Counted[], count: (players: number) => string): Choice[] =>
  items.map((item) => ({ value: item.value, label: sourceName(item.value), count: count(item.players), hint: sourceId(item.value) || undefined }));
