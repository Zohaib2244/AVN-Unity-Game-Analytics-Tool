import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { Checklist, GameRow, Switch } from './parts';
import type { ExperimentalGame } from './types';

afterEach(cleanup);

it('a switch says its state, flips on click and can be locked', async () => {
  const user = userEvent.setup();
  const onChange = vi.fn();
  const view = render(<Switch on={false} label="Remote Config for Disc Smash" onChange={onChange} />);
  const control = screen.getByRole('switch', { name: 'Remote Config for Disc Smash' });
  expect(control).toHaveAttribute('aria-checked', 'false');
  expect(control).toHaveTextContent('Off');
  await user.click(control);
  expect(onChange).toHaveBeenCalledWith(true);
  view.rerender(<Switch on label="Remote Config for Disc Smash" onChange={onChange} disabled />);
  expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'true');
  expect(screen.getByRole('switch')).toBeDisabled();
  await user.click(screen.getByRole('switch'));
  expect(onChange).toHaveBeenCalledTimes(1);
});

it('a switch that is working can not be pressed again', () => {
  render(<Switch on label="x" busy onChange={() => {}} />);
  expect(screen.getByRole('switch')).toBeDisabled();
  expect(screen.getByRole('switch')).toHaveAttribute('aria-busy', 'true');
});

it('lists the four rollout steps in order', () => {
  render(<Checklist />);
  const steps = screen.getAllByRole('listitem').map((item) => item.textContent ?? '');
  expect(steps).toHaveLength(4);
  expect(steps[0]).toContain('Turn Remote Config on for one game');
  expect(steps[3]).toContain('turn on the next game');
});

it('keeps the rollout steps behind a fold that starts closed', () => {
  render(<Checklist />);
  const fold = document.querySelector('details')!;
  expect(fold).not.toHaveAttribute('open');
  expect(fold.querySelector('summary')).toHaveTextContent('How to roll out');
});

const row = (on: boolean): ExperimentalGame => ({ id: 'g', name: 'Disc Smash', platform: 'android', workspace_id: null, features: { remote_config: on }, rollout: null });

it('a game row names its switch by the game and says nothing more about being off', () => {
  render(<ul><GameRow game={row(false)} workspace="" locked={false} busy={false} now={0} onSwitch={() => undefined} /></ul>);
  expect(screen.getByRole('switch', { name: 'Disc Smash · Android' })).toHaveAttribute('aria-checked', 'false');
  expect(screen.queryByText(/Remote Config/)).toBeNull();
  expect(screen.queryByText(/^Off:/)).toBeNull();
});
