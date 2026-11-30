# Long-level preparation regression

The important failure was the representation of prepared Levels, not the browser's timeout.
Each per-player contribution repeated detail records across groups, then the final reducer decoded
and retained all players' details for all levels. A large, otherwise valid view exceeded the
64 MiB decoded-contribution guard. Falling back to a cold facts scan left the browser waiting on
another expensive calculation.

Version 6 splits summary contributions from player details. Final reduction keeps counts, exact
duration samples and feature totals. Immutable detail records are indexed in compressed 64-level
buckets and selected through an atomically published player-token map. Table/feature reads do not
load those details; a player drill-down loads its selected bucket. Staging cannot alter a published
answer. The 64 MiB reducer allowance remains, now conservatively charged against retained state,
with a separate 16 MiB limit per decoded summary. Existing storage, source-revision, cancellation
and lease guards still apply.

Browser Levels reads request asynchronous preparation: a healthy worker returns a short HTTP 202
while building, followed by the exact answer when ready. The UI polls with a bounded retry count,
shows a preparation message, and keeps previous results during refresh. A preparation error has a
retry action. The 60-second individual request limit is unchanged. A stopped/unavailable worker and
callers that do not request asynchronous preparation retain the live fallback.

## Reproducible capacity test

[`scripts/benchmark_levels.py`](../scripts/benchmark_levels.py) creates a **marked synthetic**
fixture: 400 players, 200 levels for most players, one player reaching 4,000 levels, changing SDK
sequence numbers/attempt/ad IDs and five events per level. It resets only derived prepared tables
between implementations. It refuses unmarked directories and applies the benchmark disk reserve.

```bash
. scripts/_env.sh
.venv/bin/python scripts/benchmark_levels.py generate --dir /tmp/avn-long-levels
.venv/bin/python scripts/benchmark_levels.py measure --dir /tmp/avn-long-levels \
  --baseline-ref <baseline-commit> --json /tmp/avn-long-levels/results.json --check-refresh
```

For a resource-limited candidate run, mount this checkout read-only and the marked fixture at
`/fixture` in the project's Python runtime image. Use `--network none --read-only --cpus 0.5
--memory 512m` and a writable scratch tmpfs, then run:

```bash
python scripts/benchmark_levels.py phase --dir /fixture \
  --output /fixture/candidate.json --check-refresh
```

Use only a synthetic fixture mount. This is a separate disposable benchmark container, not a
deployment. The baseline command needs Git to load the requested source revision; the normal
runtime image can run the candidate without Git.

## Measured result, 2026-11-12

Full machine-readable output and conditions: [`benchmarks/levels-20261112.json`](benchmarks/levels-20261112.json).

The original implementation failed preparation on **419,800 events / 4,000 levels** with
`Prepared Levels exceeds the bounded reducer memory budget`. No prepared latency is reported
for that failure. The candidate fixture began at 419,802 events because it retained two synthetic
events from an earlier refresh probe.

With **0.5 CPU / 512 MiB**, the candidate completed preparation in **127.0 seconds** and used
**122.4 MiB peak RSS** through preparation and prepared reads. The compact compressed answer was
132,600 bytes; total logical derived storage was 4.68 MB. Five reads per endpoint, using a new
Storage instance with the response cache disabled:

| Prepared answer | Median | Maximum |
| --- | ---: | ---: |
| Levels table | 602 ms | 666 ms |
| Occurrence and drop | 574 ms | 636 ms |
| Selected level's players | 1,015 ms | 1,080 ms |

Table, features and the selected player page matched live facts exactly. Raw/fact counts were
unchanged during preparation, timing and parity. The optional refresh probe then appended two
synthetic events, including activity from the long-history player: the updated generation was
ready in **25.7 seconds** and again matched live facts. Full live parity raised peak process RSS
to 297.7 MiB; that is separate from the prepared-path peak above.

These are Python computation-path measurements. They exclude HTTP encoding, transfer and browser
rendering, and do not predict production latency. The unrestricted baseline and constrained
candidate have different CPU conditions, so their preparation durations are not a speed comparison.
Initial preparation still takes about two minutes in this test; the browser now waits through
short polling requests instead of repeatedly restarting a cold calculation. A newly selected
date/filter/scope combination still needs its own prepared generation.

Regression tests cover exact parity in both scopes and both return filters, selected-level details,
storage accounting, memory refusal without publication, cancellation, source snapshots during
publication, staging isolation, prior-version failure recovery, and HTTP pending/error/ready states.
The browser regression covers preparation, keyboard retry, dense tables and existing return filters
at three widths, both themes and two palettes. A separate 250k-event synthetic game was reviewed
at 1440, 900 and 390 pixels without response mocks, with no page overflow or browser errors.

## Levels replay

Each counted player's history is replayed in Python (`journeys.player_levels`) for every date
range, live or prepared. On a synthetic 250,081-event SDK-shaped game (1,815 players, 60 days,
every event with a changing `seq` and most with unique ad/attempt IDs), the 60-day all-players
scan spent about 1.4 s reading rows from SQLite and 9 s replaying them: 2.7 s naming the
non-level events counted on each level (caption keys), 2.6 s on transitions (session lengths,
session endings, run walks), 1.1 s decoding parameters, 0.6 s on feature steps and the rest in the
loop itself. Prepared contributions add about 1.2 s of packing.

What changed, each with the same answers by construction:

- History rows that cannot be level events (by name and dictionary mappings, `may_be_level`)
  are no longer decoded; nothing reads their parameters except session endings, which still do.
- `_Features.step` work is skipped for names that are never feature events; the remaining effect
  (record a start, clear the last action) is applied inline.
- The first level-number parameter is found from a per-shape list of level-ish names instead of a
  regex per parameter per event, and shared by the table and feature counts.
- Session lengths are worked out only for sessions a record asks for, reusing decoded parameters;
  session runs are walked only when asked; an ending's ad closings are read only when an ad is
  reached; the last event in seq order is found without sorting.
- Smaller costs: `isinstance(x, int | float)` built a union per call (now a tuple), a progress
  dict was built for every `setdefault`, the hidden flag and power-up name test are remembered per
  name, caption keys reuse their merged field list, parameters are decoded with the JSON scanner
  directly (falling back to `json.loads` for anything but exactly one value), and the prepared
  byte allowance counts UTF-8 bytes once per row.

No answer format, schema or `VERSION` changed. Prepared contributions are byte-identical (summary
and detail payloads compared directly; tokens are random as before).

Measured on that game, fresh process per run, reference and new runs alternated, median of 3
(4-core i5, the box under other load, so CPU and wall agree within 1%):

| Case | Before | After | Speed-up |
| --- | ---: | ---: | ---: |
| Live Levels, 30 days, all players | 7.73 s | 5.48 s | 1.41× |
| Live Levels, 60 days, all players | 10.73 s | 7.81 s | 1.37× |
| Live Levels, 30 days, first session | 3.96 s | 3.12 s | 1.27× |
| Live Levels, 60 days, first session | 5.77 s | 4.42 s | 1.31× |
| Prepared contributions, 30 days | 163 players/s | 221 players/s | 1.36× |
| Prepared contributions, 60 days | 160 players/s | 217 players/s | 1.36× |

Exactness was checked against the unchanged modules on that game for three ranges, both scopes and
four filter sets (scan totals, rendered table and features, every group's resolved player records
and every prepared contribution), and again with a dictionary using labels, hidden events,
version-scoped and `seq`-based level mappings. What remains is spread thin: caption keys for
counted non-level events (about 2 s) and transitions (about 1.8 s) are the largest parts.
