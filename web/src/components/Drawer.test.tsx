import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { Drawer } from './Drawer';

afterEach(cleanup);

function Form({ onClose }: { onClose: () => void }) {
  const [text, setText] = useState('');
  // A new function on every redraw, as callers write it.
  return <Drawer open onClose={() => onClose()} title="Add"><input aria-label="Key" value={text} onChange={(event) => setText(event.target.value)} /></Drawer>;
}

it('keeps the cursor in the field while typing, and still closes on Escape', async () => {
  const onClose = vi.fn();
  const user = userEvent.setup();
  render(<Form onClose={onClose} />);
  const field = screen.getByRole('textbox', { name: 'Key' });
  await user.click(field);
  await user.keyboard('max_lives');
  expect(field).toHaveValue('max_lives');
  expect(field).toHaveFocus();
  await user.keyboard('{Escape}');
  expect(onClose).toHaveBeenCalledTimes(1);
});
