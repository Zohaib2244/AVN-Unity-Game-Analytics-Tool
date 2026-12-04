import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { Pick, pickerWidth } from './Pick';

afterEach(cleanup);

const options = (count: number) => Array.from({ length: count }, (_item, index) => ({ value: `a${index}`, label: `Agent ${index}` }));

it('a plain picker with seven choices or fewer has no search', async () => {
  const user = userEvent.setup();
  render(<Pick plain label="Agent" value="a0" options={options(7)} onChange={() => undefined} />);
  await user.click(screen.getByRole('button', { name: 'Agent' }));
  expect(screen.queryByRole('searchbox')).toBeNull();
  expect(screen.getAllByRole('radio')).toHaveLength(7);
});

it('a plain picker with more than seven choices opens with a focused search that filters', async () => {
  const user = userEvent.setup();
  const onChange = vi.fn();
  render(<Pick plain label="Agent" value="a0" options={options(12)} onChange={onChange} />);
  await user.click(screen.getByRole('button', { name: 'Agent' }));
  const search = screen.getByRole('searchbox', { name: 'Search agent' });
  expect(search).toHaveFocus();
  await user.type(search, 'Agent 11');
  expect(screen.getAllByRole('radio')).toHaveLength(1);
  await user.click(screen.getByRole('radio', { name: 'Agent 11' }));
  expect(onChange).toHaveBeenCalledWith('a11');
});

it('a long list can be grouped by its own rule or kept flat', async () => {
  const user = userEvent.setup();
  const many = Array.from({ length: 15 }, (_item, index) => ({ value: `m${index}`, label: `${index < 8 ? 'Retention' : 'Revenue'} ${index}` }));
  const view = render(<Pick plain label="Measure" value="m0" options={many} groupBy={(item) => item.label.split(' ')[0]!} onChange={() => undefined} />);
  await user.click(screen.getByRole('button', { name: 'Measure' }));
  expect([...document.querySelectorAll('.option-group > summary')].map((node) => node.textContent)).toEqual(['Retention', 'Revenue']);
  view.unmount();
  render(<Pick plain label="Measure" value="m0" options={many} groupBy={null} onChange={() => undefined} />);
  await user.click(screen.getByRole('button', { name: 'Measure' }));
  expect(document.querySelectorAll('.option-group')).toHaveLength(0);
});

it('the popover widens for long labels, within limits', () => {
  expect(pickerWidth(['Short'])).toBe(300);
  expect(pickerWidth(['x'.repeat(40)])).toBe(384);
  expect(pickerWidth(['x'.repeat(200)])).toBe(440);
});
