import { render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { DeliveryReport, type Stats } from './Delivery';

const stats: Stats = {
  days: 7,
  published_version: 2,
  totals: { served: 12, players: 8, missed: 2, applied: 10, client_failures: 1 },
  summary: 'The server answered 12 config fetches; the SDK reported 10 applied launches. 2 server-side fetches were missed.',
  trend: [{ day: '2026-12-14', served: 10, fresh: 7, cached: 2, default: 1, failures: 1, failure_reasons: { timeout: 1 }, server_served: 12, server_missed: 2 }],
  latency: { median_ms: 31.4, p95_ms: 95.6 },
  variables: [{ key: 'shop.price', type: 'float', fetches: 12, players: 8, value_mix: { default: 4, 'override:o1': 5, 'test:t1:B': 3 }, last_published_change: { version: 2, at: '2026-12-13T10:00:00Z' } }],
  by_app_version: [{ name: '1.4.0', served: 8, missed: 2, failure_rate: 0.2, latest_percent: 75, latest: 6 }],
  by_platform: [],
  missed_breakdown: { client_failures: { timeout: 1 }, fallback_launches: { cached: 2 }, server: { refused: 1, error: 1 } },
};

describe('Delivery report', () => {
  it('shows server delivery, unique players, value mix, and actionable missed reasons', () => {
    render(<DeliveryReport stats={stats} days="7" chart="served" onDays={vi.fn()} onChart={vi.fn()} />);
    expect(screen.getByText(stats.summary)).toBeInTheDocument();
    expect(screen.getByText('31.4 ms')).toBeInTheDocument();
    const variable = screen.getByRole('row', { name: /shop.price/ });
    expect(within(variable).getByText('float')).toBeInTheDocument();
    expect(within(variable).getByText('12')).toBeInTheDocument();
    expect(within(variable).getByText('8')).toBeInTheDocument();
    expect(within(variable).getByText('5')).toBeInTheDocument();
    expect(within(variable).getByText('Override o1')).toBeInTheDocument();
    expect(within(variable).getByText('Test arm t1:B')).toBeInTheDocument();
    expect(screen.getByText('The request took too long. Check server response time and the SDK timeout.')).toBeInTheDocument();
    expect(screen.getByText('The SDK used cached values instead of a fresh response at launch. Check client failure reasons and keep cached values enabled.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'By app version' })).toBeInTheDocument();
    expect(screen.getByText('75.0%')).toBeInTheDocument();
  });
});
