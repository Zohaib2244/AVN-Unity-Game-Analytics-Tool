import { useState } from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it } from 'vitest';
import { AccessPicker } from './AccessPicker';

afterEach(cleanup);

it('keeps hidden selections while searching, selects visible matches, and clears the selection', async () => {
  const user = userEvent.setup();
  const options = [
    { value: 'oak', label: 'Oak · iOS' },
    { value: 'pine-android', label: 'Pine · Android' },
    { value: 'pine-ios', label: 'Pine · iOS' },
    { value: 'ash', label: 'Ash · Android' },
  ];
  function Picker() {
    const [chosen, setChosen] = useState(['oak']);
    return <AccessPicker label="Games" searchLabel="Search games" options={options} chosen={chosen} onChange={setChosen} />;
  }
  render(<Picker />);
  const search = screen.getByRole('searchbox', { name: 'Search games' });
  await user.type(search, 'PINE');
  expect(screen.getAllByRole('menuitemcheckbox')).toHaveLength(2);
  expect(screen.getByRole('status')).toHaveTextContent('1 selected');
  await user.click(screen.getByRole('button', { name: 'Select all' }));
  expect(screen.getAllByRole('menuitemcheckbox', { checked: true })).toHaveLength(2);
  expect(screen.getByRole('status')).toHaveTextContent('3 selected');
  await user.clear(search);
  expect(screen.getByRole('menuitemcheckbox', { name: 'Oak · iOS' })).toHaveAttribute('aria-checked', 'true');
  expect(screen.getByRole('menuitemcheckbox', { name: 'Ash · Android' })).toHaveAttribute('aria-checked', 'false');
  await user.type(search, 'pine');
  await user.click(screen.getByRole('button', { name: 'Clear' }));
  await user.clear(search);
  expect(screen.getAllByRole('menuitemcheckbox', { checked: false })).toHaveLength(4);
  expect(screen.getByRole('status')).toHaveTextContent('0 selected');
});
