export type Mix = Record<string, number>;
export type DeliveryVariable = {
  key: string;
  type: string;
  fetches: number;
  players: number;
  value_mix: Mix;
  last_published_change: { version: number; at: string } | null;
};
export type VariableSort = 'key' | 'type' | 'fetches' | 'players' | 'latest';

export function sortVariables(rows: DeliveryVariable[], key: VariableSort, desc: boolean): DeliveryVariable[] {
  return [...rows].sort((a, b) => {
    const left = key === 'latest' ? a.last_published_change?.version ?? 0 : a[key];
    const right = key === 'latest' ? b.last_published_change?.version ?? 0 : b[key];
    const order = typeof left === 'number' && typeof right === 'number'
      ? left - right
      : String(left).localeCompare(String(right));
    return (desc ? -order : order) || a.key.localeCompare(b.key);
  });
}

export function sourceCount(mix: Mix, source: string): number {
  return Object.entries(mix)
    .filter(([name]) => name === source || name.startsWith(`${source}:`))
    .reduce((sum, [, count]) => sum + count, 0);
}
