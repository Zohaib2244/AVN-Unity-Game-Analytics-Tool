import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { Catalog, EventRule } from '@/lib/types';
import { RuleList } from './EventRule';

const catalog: Catalog = { events: [
  { name: 'level_start', count: 10, params: [{ key: 'level', count: 10, values: ['1', '2'] }, ...Array.from({ length: 24 }, (_, i) => ({ key: `PARAM_${i}`, count: 2, values: [] }))] },
  { name: 'purchase', count: 2, params: [] },
  ...Array.from({ length: 13 }, (_, i) => ({ name: `SCREEN_${i}`, count: 2, params: [] })),
] };
function Harness() {
  const [rules, setRules] = useState<EventRule[]>([]);
  return <RuleList rules={rules} catalog={catalog} onChange={setRules} blank={(c) => ({ event: c.events[0]?.name || '', param: '', op: 'eq', value: '' })} addLabel="Add a condition" empty="No conditions yet." />;
}

describe('RuleList', () => {
  it('opens a low catalog picker above its trigger and closes when the trigger scrolls away', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.click(screen.getByRole('button', { name: 'Add a condition' }));
    const trigger = screen.getByRole('button', { name: 'Event' });
    const bounds = vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(new DOMRect(20, window.innerHeight - 70, 220, 38));
    await user.click(trigger);
    expect(screen.getByRole('dialog')).toHaveClass('above');
    bounds.mockReturnValue(new DOMRect(20, -90, 220, 38));
    fireEvent.scroll(document);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('adds a row, edits it, and removing it clears the list', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    expect(screen.getByText('No conditions yet.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Add a condition' }));
    expect(screen.getAllByLabelText('Event')).toHaveLength(1);
    expect(screen.getByLabelText('Event')).toHaveTextContent('level_start');
    // Picking a parameter shows the condition; "any value" needs no value field.
    await user.click(screen.getByLabelText('Only when this parameter…'));
    const params = screen.getByRole('searchbox', { name: 'Search parameters' });
    expect(params).toHaveFocus();
    await user.click(screen.getByText('P', { selector: 'summary' }));
    expect(screen.getByRole('radio', { name: 'PARAM_23', hidden: true }).closest('details')).not.toHaveAttribute('open');
    await user.type(params, 'level');
    expect(screen.queryByText('PARAM_23')).not.toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'level' }));
    expect(screen.getByLabelText('Condition')).toHaveValue('exists');
    expect(screen.queryByLabelText('Value')).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText('Condition'), 'gte');
    await user.type(screen.getByLabelText('Value'), '12');
    expect(screen.getByLabelText('Value')).toHaveValue('12');
    // Changing the event resets the parameter test.
    await user.click(screen.getByLabelText('Event'));
    const events = screen.getByRole('searchbox', { name: 'Search events' });
    expect(events).toHaveFocus();
    await user.type(events, 'purchase');
    expect(screen.queryByRole('radio', { name: 'level_start' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'purchase' }));
    expect(screen.getByLabelText('Only when this parameter…')).toHaveTextContent('+ only when a parameter…');
    expect(screen.queryByLabelText('Condition')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Add a condition' }));
    expect(screen.getAllByLabelText('Event')).toHaveLength(2);
    await user.click(screen.getAllByRole('button', { name: 'Remove this rule' })[0]!);
    await user.click(screen.getByRole('button', { name: 'Remove this rule' }));
    expect(screen.queryByLabelText('Event')).not.toBeInTheDocument();
    expect(screen.getByText('No conditions yet.')).toBeInTheDocument();
  });
});
