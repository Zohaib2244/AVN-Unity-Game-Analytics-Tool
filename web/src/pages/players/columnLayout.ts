import type { EventRule } from '@/lib/types';
import { COLUMN_CHOICES, MAX_METRICS, metricLabel, sortAfterRemoval } from './rules';

export type AddedColumn = EventRule & { _columnId: string };
export type ColumnLayout = { metrics: AddedColumn[]; columns?: string[]; columnOrder?: string[] };
type TableView = ColumnLayout & { sort: string; order: 'asc' | 'desc' };

export const addedColumn = (rule: EventRule): AddedColumn => ({
  ...rule, _columnId: `added-${crypto.getRandomValues(new Uint32Array(4)).join('-')}`,
});

export function columnLayout({ metrics, columns, columnOrder }: ColumnLayout) {
  const choices: typeof COLUMN_CHOICES = [...COLUMN_CHOICES.slice(0, -1), ...metrics.map((metric) => ({ key: metric._columnId, label: metricLabel(metric), on: true })), COLUMN_CHOICES[COLUMN_CHOICES.length - 1]!];
  const keys = choices.map((choice) => choice.key);
  const defaults = choices.filter((choice) => choice.on).map((choice) => choice.key);
  const order = columnOrder ? [...columnOrder.filter((key) => keys.includes(key)), ...keys.filter((key) => !columnOrder.includes(key))] : keys;
  const shown = (columns ?? defaults).filter((key) => keys.includes(key));
  return { choices, keys, defaults, order, shown };
}

export function removeColumn<T extends TableView>(view: T, key: string): T {
  const at = view.metrics.findIndex((metric) => metric._columnId === key);
  if (at < 0) return view;
  const sort = sortAfterRemoval(view.sort, at);
  return {
    ...view,
    metrics: view.metrics.filter((metric) => metric._columnId !== key),
    columns: view.columns?.filter((column) => column !== key),
    columnOrder: view.columnOrder?.filter((column) => column !== key),
    sort,
    order: sort === 'last_seen' && view.sort !== 'last_seen' ? 'desc' : view.order,
  };
}

export function insertColumn<T extends TableView>(view: T, metric: AddedColumn, at = view.metrics.length, place?: { index: number; shown: boolean }): T {
  const key = metric._columnId;
  if (view.metrics.length >= MAX_METRICS || view.metrics.some((item) => item._columnId === key)) return view;
  const metrics = [...view.metrics];
  metrics.splice(at, 0, metric);
  const sortIndex = /^metric(\d+)$/.exec(view.sort)?.[1];
  const sort = sortIndex != null && Number(sortIndex) >= at ? `metric${Number(sortIndex) + 1}` : view.sort;
  const layout = columnLayout(view);
  const columns = place?.shown === false ? layout.shown : [...layout.shown, key];
  const columnOrder = [...layout.order];
  columnOrder.splice(place?.index ?? columnOrder.indexOf('country'), 0, key);
  return { ...view, metrics, columns, columnOrder, sort };
}
