import { dailyAverage, percentChange, pointChange, previousRange, releaseMarks } from './headline';

describe('headline numbers', () => {
  it('compares with the same number of days just before', () => {
    expect(previousRange({ from: '2026-01-08', to: '2026-01-14' })).toEqual({ from: '2026-01-01', to: '2026-01-07' });
  });

  it('averages daily players from the first day with data', () => {
    const series = [0, 0, 4, 0, 8].map((value, index) => ({ day: `2026-01-0${index + 1}`, value }));
    expect(dailyAverage(series)).toBe(4);
    expect(dailyAverage(series.map((point) => ({ ...point, value: 0 })))).toBeNull();
  });

  it('says nothing when there is no earlier figure', () => {
    expect(percentChange(5, 0)).toBeNull();
    expect(percentChange(null, 5)).toBeNull();
    expect(percentChange(12, 10)).toEqual({ direction: 'up', amount: 20 });
    expect(percentChange(9, 10)).toEqual({ direction: 'down', amount: 10 });
    expect(pointChange(12.9, 12.9)).toEqual({ direction: 'same', amount: 0 });
    expect(pointChange(11.1, 12.9)).toEqual({ direction: 'down', amount: 1.8 });
  });

  it('marks each release day in the range once', () => {
    const builds = [
      { at: '2026-01-02T12:00:00+00:00', app_version: '1.2.0' },
      { at: '2026-01-05T12:00:00+00:00', app_version: '1.10.0' },
      { at: '2026-01-05T13:00:00+00:00', app_version: '1.9.0' },
      { at: '2026-01-05T14:00:00+00:00', app_version: '1.9.0' },
      { at: '2025-12-01T12:00:00+00:00', app_version: '1.0.0' },
    ];
    expect(releaseMarks(builds, { from: '2026-01-01', to: '2026-01-31' })).toEqual([
      { day: '2026-01-02', label: 'v1.2.0' },
      { day: '2026-01-05', label: 'v1.10.0 +1' },
    ]);
  });
});
