import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
const read = vi.hoisted(() => ({ value: undefined as unknown }));
vi.mock('@/api', async (original) => ({
  ...(await original<typeof import('@/api')>()),
  useRead: () => ({ data: read.value, isError: false, isFetching: false, fetchStatus: 'idle', refetch: () => {} }),
}));
import { ToastProvider } from '@avn/ui';
import { ApiKeyPanel, DeleteGameDialog, ReplaceKeyDialog } from './GameSettings';

const game = { name: 'Tiny Adventures', bundle_id: 'com.studio.tiny', events: 1234 };

describe('DeleteGameDialog', () => {
  it('keeps "Delete game" disabled until the bundle ID is typed, then confirms', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    render(<DeleteGameDialog game={game} open onClose={() => {}} onConfirm={onConfirm} />);
    expect(screen.getByRole('heading', { name: 'Delete Tiny Adventures?' })).toBeInTheDocument();
    expect(screen.getByText(/its API key/)).toBeInTheDocument();
    const button = screen.getByRole('button', { name: 'Delete game' });
    expect(button).toBeDisabled();
    const input = screen.getByLabelText(/to confirm/);
    await user.type(input, 'com.studio.wrong');
    expect(button).toBeDisabled();
    await user.clear(input);
    await user.type(input, 'com.studio.tiny');
    expect(button).toBeEnabled();
    await user.click(button);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});

describe('API key', () => {
  const apiKey = { id: 'k1', prefix: 'avn_abcdefgh', api_key: 'avn_abcdefghSECRETSECRETSECRETSECRETSECRETWXYZ', created_at: '2026-12-01T10:00:00Z' };

  it('shows the one key masked until Show, with no way to add another', () => {
    read.value = apiKey;
    render(<ToastProvider><ApiKeyPanel game={{ id: 'g1' } as never} /></ToastProvider>);
    expect(screen.getByText('avn_abcdefgh…WXYZ')).toBeInTheDocument();
    expect(screen.queryByText(apiKey.api_key)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show' }));
    expect(screen.getByText(apiKey.api_key)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy key' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /create|add|delete/i })).toBeNull();
  });

  it('replaces the key only after the bundle ID is typed', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    render(<ReplaceKeyDialog game={game} open onClose={() => {}} onConfirm={onConfirm} />);
    expect(screen.getByText(/stop sending events/)).toBeInTheDocument();
    const button = screen.getByRole('button', { name: 'Replace key' });
    expect(button).toBeDisabled();
    await user.type(screen.getByLabelText(/to confirm/), 'com.studio.tiny');
    await user.click(button);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});
