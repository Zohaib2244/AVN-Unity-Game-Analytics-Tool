import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it } from 'vitest';
import { RecentActivity } from './Team';

afterEach(() => { cleanup(); localStorage.clear(); });

it('starts collapsed, expands, and remembers the choice when revisited', async () => {
  const user = userEvent.setup();
  const items = [{ at: '2026-11-01T13:00:00Z', actor: 'review@example.test', action: 'game.register', game_id: null, detail: 'Hazelnut Valley' }];
  const view = render(<RecentActivity items={items} names={{}} />);
  const summary = screen.getByText('Recent activity').closest('summary')!;
  expect(summary).toHaveTextContent('Recent activity · 1 change');
  expect(summary.closest('details')).not.toHaveAttribute('open');
  await user.click(summary);
  expect(summary.closest('details')).toHaveAttribute('open');
  expect(screen.getByRole('table')).toHaveTextContent('Hazelnut Valley');
  await waitFor(() => expect(localStorage.getItem('avn-team-disclosures')).toContain('true'));
  view.unmount();
  render(<RecentActivity items={items} names={{}} />);
  expect(screen.getByText('Recent activity').closest('details')).toHaveAttribute('open');
});
