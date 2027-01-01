import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Room } from '../experiments/types';
import { SplitStart } from './SplitStart';

const room: Room = { fits: false, same_variable: null, tests: [
  { id: 'a', name: 'Ad delay', status: 'running', share_percent: 100, split_percent: 50, days: 14, split_days: 28, max_days: 42, split_too_long: false },
  { id: 'b', name: 'Level order', status: 'draft', share_percent: 100, split_percent: 50, days: 24, split_days: 47, max_days: 42, split_too_long: true },
] };

describe('SplitStart', () => {
  it('shows both tests, warns when one would run out of days, and sends the split it showed', async () => {
    const onStart = vi.fn().mockResolvedValue(undefined);
    const onClose = vi.fn();
    render(<SplitStart room={room} starting="b" open onClose={onClose} onStart={onStart} />);
    expect(screen.getByRole('row', { name: 'Ad delay 100% 50% 14 28' })).toBeTruthy();
    expect(screen.getByRole('row', { name: 'Level order — 50% — 47' })).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('Level order stops after 42 days');
    await userEvent.click(screen.getByRole('button', { name: 'Split and start' }));
    expect(onStart).toHaveBeenCalledWith({ a: 50, b: 50 });
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('warns about an undecided test on the same variable and can queue instead', async () => {
    const onQueue = vi.fn().mockResolvedValue(undefined);
    render(<SplitStart room={{ ...room, same_variable: 'Ad delay' }} starting="b" open onClose={vi.fn()} onQueue={onQueue} onStart={vi.fn()} />);
    expect(screen.getByText(/Ad delay changes the same variable and isn’t decided yet/)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Queue it instead' }));
    expect(onQueue).toHaveBeenCalled();
  });

  it('keeps the dialog open with the reason when the server refuses', async () => {
    const onClose = vi.fn();
    render(<SplitStart room={room} starting="b" open onClose={onClose} onStart={() => Promise.reject(new Error('The running tests changed. Check the split again.'))} />);
    await userEvent.click(screen.getByRole('button', { name: 'Split and start' }));
    expect(await screen.findByText(/running tests changed/)).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });
});
