import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { UseQueryResult } from '@tanstack/react-query';
import { DEFINITIONS, DefinedLabel, LoadError, QueryRegion } from './feedback';
import { ApiError } from '@/api/client';

describe('definitions', () => {
  it('every key-number label the pages draw says how it is counted', () => {
    for (const label of ['Players', 'Sessions', 'Daily active', 'Stickiness', 'Levels seen', 'Conversion']) expect(DEFINITIONS[label]![0].length).toBeGreaterThan(20);
  });
  it('a label with a definition becomes a focusable dotted term; one without stays plain text', () => {
    render(<><DefinedLabel label="Players" /><DefinedLabel label="Something else" /></>);
    expect(screen.getByText('Players')).toHaveClass('def');
    expect(screen.getByText('Players')).toHaveAttribute('tabindex', '0');
    expect(screen.getByText('Something else').closest('.def')).toBeNull();
  });
});

describe('Archive-limited answers', () => {
  function query(data: Record<string, unknown>, refetch = vi.fn()) {
    return { data, refetch } as unknown as UseQueryResult<Record<string, unknown>>;
  }

  it('keeps results visible beside a live-range notice', () => {
    render(<QueryRegion query={query({ history_note: 'Live data only for part of this range.' })}>
      {() => <div>Results</div>}
    </QueryRegion>);
    expect(screen.getByRole('status')).toHaveTextContent('Live data only for part of this range.');
    expect(screen.getByText('Results')).toBeVisible();
  });

  it('shows a catch-up state and rechecks it without rendering incomplete results', () => {
    const refetch = vi.fn();
    const pending = {
      ...query({}, refetch), data: undefined, isError: true,
      error: new ApiError('Levels are catching up with archived events.', 409, 'catching_up'),
    } as UseQueryResult<Record<string, unknown>>;
    render(<QueryRegion query={pending}>{() => <div>Results</div>}</QueryRegion>);
    expect(screen.getByRole('status')).toHaveTextContent('Levels are catching up');
    expect(screen.queryByText('Results')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    expect(refetch).toHaveBeenCalledOnce();
  });
});

describe('LoadError', () => {
  it('offers a retry, a reload for an expired session, and nothing for a forbidden read', () => {
    const { rerender } = render(<LoadError error={new ApiError('Boom', 500)} onRetry={() => {}} />);
    expect(screen.getByRole('button')).toHaveTextContent('Try again');
    rerender(<LoadError error={new ApiError('Expired', 401)} />);
    expect(screen.getByRole('button')).toHaveTextContent('Reload page');
    rerender(<LoadError error={new ApiError('No', 403)} />);
    expect(screen.queryByRole('button')).toBeNull();
  });
});
