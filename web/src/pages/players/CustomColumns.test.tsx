import { readFileSync } from 'node:fs';
import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { Catalog, EventRule } from '@/lib/types';
import { CustomColumns } from './CustomColumns';

const catalog: Catalog = {
  events: [
    { name: 'SCREEN_ANALYSIS', count: 120, params: [{ key: 'SCREEN', values: ['home', 'rate_us'] }, { key: 'ITEM', values: ['1', '2', '3', '4', '5'] }] },
    { name: 'level_start', count: 40, params: [{ key: 'level', values: ['1'] }] },
    ...Array.from({ length: 13 }, (_, index) => ({ name: `SYNTHETIC_${index}`, count: 1, params: [] })),
  ],
} as Catalog;
const styles = readFileSync('src/styles/app.css', 'utf8');

const draw = (metrics: EventRule[]) => {
  const onSave = vi.fn();
  const onRemove = vi.fn();
  render(<CustomColumns metrics={metrics.map((metric, index) => ({ ...metric, _columnId: `col${index}` }))} catalog={catalog} onSave={onSave} onRemove={onRemove} />);
  return { onSave, onRemove };
};

describe('CustomColumns', () => {
  it('adds a value column in three steps: the event, where SCREEN equals rate_us, then ITEM’s latest value', async () => {
    const user = userEvent.setup();
    const { onSave } = draw([]);
    await user.click(screen.getByRole('button', { name: /Add column/ }));
    const search = screen.getByRole('searchbox', { name: 'Search events' });
    expect(search).toHaveFocus();
    await user.type(search, 'screen');
    expect(screen.queryByText('SYNTHETIC_1')).not.toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: /SCREEN_ANALYSIS/ }));
    const parameter = screen.getByRole('button', { name: 'Only when parameter' });
    await user.click(parameter);
    expect(screen.getByRole('searchbox', { name: 'Search parameters' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(parameter).toHaveFocus();
    await user.click(parameter);
    await user.click(screen.getByRole('radio', { name: 'SCREEN' }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Only when condition' }), 'eq');
    await user.type(screen.getByRole('combobox', { name: 'Only when value' }), 'rate_us');
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.click(screen.getByRole('button', { name: 'Its value' }));
    expect(screen.getByRole('button', { name: 'Its value' })).toHaveAttribute('aria-pressed', 'true');
    // the parameter shown starts at the first one the narrowing doesn't fix
    expect(screen.getByRole('radio', { name: 'ITEM' })).toBeChecked();
    expect(screen.getByText('ITEM from SCREEN_ANALYSIS where SCREEN equals rate_us (latest)')).toBeInTheDocument();
    await user.type(screen.getByRole('textbox', { name: 'Column name' }), 'Rating');
    await user.click(within(screen.getByText('Back').closest('.pop-foot') as HTMLElement).getByRole('button', { name: 'Add column' }));
    expect(onSave).toHaveBeenCalledWith({ event: 'SCREEN_ANALYSIS', param: 'SCREEN', op: 'eq', value: 'rate_us', agg: 'value_last', of: 'ITEM', label: 'Rating', tests: [] }, undefined);
  });

  it('shows each column as a chip that opens its editor at “Show”', async () => {
    const user = userEvent.setup();
    const rating: EventRule = { event: 'SCREEN_ANALYSIS', param: 'SCREEN', op: 'eq', value: 'rate_us', agg: 'value_last', of: 'ITEM' };
    const { onSave, onRemove } = draw([rating]);
    const chip = screen.getByRole('button', { name: 'ITEM · rate_us' });
    expect(chip).toHaveAttribute('title', 'ITEM from SCREEN_ANALYSIS where SCREEN equals rate_us (latest)');
    await user.click(chip);
    await user.click(screen.getByRole('radio', { name: 'Most common' }));
    await user.click(screen.getByRole('button', { name: 'Save column' }));
    expect(onSave).toHaveBeenLastCalledWith({ ...rating, _columnId: 'col0', agg: 'value_common', label: '', tests: [] }, 'col0');
    await user.click(screen.getByRole('button', { name: 'Remove the column “ITEM · rate_us”' }));
    expect(onRemove).toHaveBeenLastCalledWith('col0');
  });

  it.each(['Next', 'Show'])('initializes the new value parameter when entering Show through %s', async (route) => {
    const user = userEvent.setup();
    const { onSave } = draw([{ event: 'SCREEN_ANALYSIS', param: '', op: 'eq', value: '', agg: 'value_common', of: 'ITEM', label: 'Rating' }]);
    await user.click(screen.getByRole('button', { name: 'Rating' }));
    await user.click(screen.getByRole('button', { name: /Event$/ }));
    await user.click(screen.getByRole('radio', { name: /level_start/ }));
    await user.click(screen.getByRole('button', { name: new RegExp(`${route}$`) }));
    expect(screen.getByRole('radio', { name: 'level' })).toBeChecked();
    expect(screen.getByText('level from level_start (most common)')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save column' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ event: 'level_start', of: 'level', agg: 'value_common' }), 'col0');
  });

  it('reveals a long one-line summary on Enter and on click', async () => {
    const user = userEvent.setup();
    const event = 'DEEP_LINK_TO_A_VERY_LONG_SCREEN_NAME_WITH_MANY_DISTINCT_WORDS';
    draw([{ event, param: '', op: 'eq', value: '', agg: 'count', label: 'Long screen' }]);
    await user.click(screen.getByRole('button', { name: 'Long screen' }));
    const trigger = screen.getByRole('button', { name: `Column summary: How many times they did ${event}` });
    const expanded = document.getElementById(trigger.getAttribute('aria-controls')!)!;
    expect(expanded).not.toBeVisible();
    trigger.focus();
    await user.keyboard('{Enter}');
    expect(expanded).toBeVisible();
    expect(expanded).toHaveTextContent(event);
    await user.click(trigger);
    expect(expanded).not.toBeVisible();
    expect(styles).toMatch(/\.col-summary button span \{[^}]*text-overflow: ellipsis;[^}]*white-space: nowrap;/);
  });

  it('keeps the editor body separate from the pinned Back and Save actions and caps the phone sheet', async () => {
    const user = userEvent.setup();
    draw([{ event: 'level_start', param: '', op: 'eq', value: '', label: 'Starts' }]);
    await user.click(screen.getByRole('button', { name: 'Starts' }));
    const dialog = screen.getByRole('dialog');
    const body = dialog.querySelector('.pop-scroll')!;
    expect(body).toContainElement(screen.getByRole('textbox', { name: 'Column name' }));
    expect(body).not.toContainElement(screen.getByRole('button', { name: 'Back' }));
    expect(body).not.toContainElement(screen.getByRole('button', { name: 'Save column' }));
    expect(dialog).toHaveClass('bounded-picker');
    expect(styles).toMatch(/@media \(max-width: 700px\) \{\s*body \.pop\.bounded-picker \{[^}]*max-height: 60dvh;/);
    expect(styles).toMatch(/\.col-edit-pop \.pop-foot \{[^}]*flex: none;/);
  });

  it('stops at three columns', () => {
    const count: EventRule = { event: 'level_start', param: '', op: 'eq', value: '', agg: 'count' };
    draw([count, count, count]);
    expect(screen.getByRole('button', { name: /Add column/ })).toBeDisabled();
  });
});
