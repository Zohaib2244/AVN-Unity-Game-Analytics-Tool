# Load times and size, November 2026

What made pages slow as games grew, what was changed, and what it measured. Numbers are from a
synthetic game shaped like the current Unity plugin (`scripts/benchmark.py generate --shape sdk`):
250,081 events over 60 days, 436 MB, about 1,750 bytes per event. Full figures:
[`benchmarks/load-20261119.json`](benchmarks/load-20261119.json).

## Why pages slowed down as data grew

1. **Whole-history counts on every page load.** Events, Event setup, Discovery, the dictionary
   import and the mappings check counted (and parsed the parameters of) every event the game
   ever sent, whatever dates were picked. They grew with history, not with the range.
2. **Raw JSON reads where the facts already had the answer.** Retention read every session start
   of all time from the raw JSON; device specs scanned every event to find one player's phone;
   event activity (an MCP and NutBot tool) parsed every event's JSON.
3. **Repeated passes.** The filter menus made five full passes over the range; event detail
   expanded every parameter twice; Players replayed every session twice in Python.
4. **The website shipped as one 1.17 MB script, uncompressed** (the reverse proxy does not
   compress this site), and every page waited for all of it.
5. **Levels and Overview computed live** take seconds per request on this size (8 s and 2 s);
   prepared answers (`AVN_ANALYTICS_READ_MODE=prepared` with the worker running) answer the same
   in 28 ms and 5 ms. When the worker is stopped they fall back to the live computation.

## What changed

- `event_stats.py` keeps all-time totals per event name, per (event, app version, parameter,
  JSON type) and the distinct (event, player) pairs, extended by facts `id` in short
  transactions, at most 100k facts per page load, larger backlogs by the analytics worker.
  A read is the kept totals plus a live count of newer facts, so answers stay exact. Deleting
  events, a verification repair or a facts rebuild invalidates them (triggers) and they are
  rebuilt. Cost: about 5 bytes per event (0.3%).
- The mappings verdict (`/mappings/status`, shown on several pages) stops reading once nothing
  can change the answer, and skips parsing events that can't. Same verdict, tested against the
  full read.
- Retention and device specs read the facts and event detail's list of versions reads the kept
  totals; the filter menus count
  from one row per player and dimension combination; event detail expands parameters once;
  Players replays each player's sessions once for both session columns; level captions work out
  name-only checks once per event shape.
- **Behaviour change:** Event setup's example values per parameter come from the same most recent
  150,000 events the page already reads, instead of every event ever.
- The admin app gzip-compresses answers and website files (level 5, from 1 KB; NutBot's line
  stream and MCP event streams are left alone). Built website files were already cached for a
  year by name.
- The website loads each page's code when it is first opened and fetches the rest while the
  browser is idle; libraries (React, TanStack, Motion, `@avn/ui`, Radix) are separate files that
  stay cached across releases.

| Request (250k events, warm, cache off) | Before | After |
| --- | ---: | ---: |
| Events | 4.14 s | 0.73 s |
| Discovery | 3.88 s | 0.01 s |
| Retention | 1.79 s | 0.37 s |
| Mappings check (all rules met) | 1.85 s* | 0.003 s |
| Filter menus (facets) | 1.13 s | 0.76 s |
| Event detail | 2.24 s | 1.40 s |
| Players | 2.09 s | 1.80 s |
| Device specs (SQL part) | 3.0 s | < 1 ms |
| Event activity (MCP/NutBot, one condition) | 1.72 s | 0.56 s |
| Data health (MCP/NutBot, 100k events in window) | 0.99 s | 0.48 s |
| Ads delivery / placements | built the ad table 2x | once per request |

\* 6.4 s through Python on the same data; the fixture's standard mapping includes a Restarted rule
it never sends, so its own check reads to the end (0.4 s) as it must.

Whole-history requests now stay flat as history grows; the others grow with the chosen range.

| Website | Before | After |
| --- | ---: | ---: |
| Script needed for the first page | 1,167 KB (one file) | about 760 KB, 386 KB as sent (gzip) |
| CSS | 315 KB | 315 KB, 59 KB as sent |
| Player timeline answer | 502 KB | 58 KB as sent |

## Size

Where an event's 1,750 bytes went: the raw row 821 (JSON envelope about 625), the facts copy 407,
and nine indexes about 520. Measured again on the same generator after the changes below:
about **1,515 bytes per event, 13% less** (raw row 585; 1,475 was measured with the facts change that was removed, which saved 40 of those). Ingest also got faster here.

- **Stored JSON without the columns it repeated.** `event_id`, `name`, `client_ts` and
  `server_ts` are columns of `events`; new events no longer repeat them inside `payload`, which
  is also written without the spaces `json.dumps` adds. `storage.full_event(row)` puts the four
  back, in the envelope's usual key order, for whoever needs the whole event (exports). About
  210 bytes per event. Every value is still stored once.
- The write-ahead log is cut back to 64 MB after checkpoints instead of staying as large as it
  ever grew.
- `python -m avn_analytics.storage_report` (owner) shows each game's size, free pages and, where
  SQLite has `dbstat`, each table and index. `--game ID --slim --yes` rewrites events stored
  before this change without the four repeated fields (only where each equals its column; a few
  thousand per transaction, collection carries on). `--compact` gives the freed pages back
  (VACUUM: 6.6 s for 450 MB on an SSD; collection waits meanwhile) and checks that every fact
  still points at its event, re-verifying them if not (SQLite keeps row numbers through VACUUM
  but does not promise it).

Not done: keying the facts by their raw row instead of the unique event ID index (about 40 bytes
per event, 2%) was built and removed: it changes the facts schema, which makes every service drop
and rebuild each game's facts at startup (a deploy failed on that). Leaving out envelope keys whose value is null (about 55 bytes per event, 4%) would
change what exports contain (`json_type` tells a missing key from a null one). Binary JSON
(JSONB) for the facts' parameters measured 11% smaller there and 15% faster to read.

## Hourly activity rows, November 30

`activity.py` keeps one row per hour, event name, session and dimensions (about 6 events per row
on the SDK-shaped game) beside the facts; Overview, the filter menus, Events and the Games list
count from them plus the newer facts, read live. Same answers (`tests/test_activity.py`), on
whole-hour ranges and time zones without a player segment; anything else reads the facts as
before. 250,081 events, warm, cache off, median of three:

| Request | Every fact | Hourly rows |
| --- | ---: | ---: |
| Overview, 7 / 30 / 60 days | 1.17 / 2.12 / 2.51 s | 0.23 / 0.41 / 0.47 s |
| Filter menus, 7 / 30 / 60 days | 0.22 / 0.77 / 1.08 s | 0.06 / 0.19 / 0.27 s |
| Events, 30 / 60 days | 0.72 / 1.06 s | 0.16 / 0.24 s |

Building the rows for all 250k facts took 0.8 s; they added 13 MB (3%) to the 377 MB database. Connections
also get a larger page cache (`AVN_SQLITE_CACHE_MB`, for the temporary tables too) and
memory-mapped reads (`AVN_SQLITE_MMAP_MB`).

## Players from the kept rows, November 30

Players (`insights.player_table`, and `players()` when it has no search, conditions, metrics or
value sort) adds its per-player columns up from the same hourly rows (which now also keep whether
a user_id was sent and the highest numeric LEVEL_NUMBER) and takes session lengths and statuses
from `activity_sessions`: one row per session and player, made from all the session's facts and
redone when facts are added to it. A kept session is used only when the read counts every one of
its facts and none is newer; the others (across a range edge, partly filtered, late events) are
replayed from their facts. Same answers (`tests/test_player_rollup.py`, including open and closed
sessions at two clock times). Same game, all environments but test ones, median of three:

| Request | Every fact | Kept rows |
| --- | ---: | ---: |
| `player_table`, 7 / 30 / 60 days | 0.40 / 1.74 / 2.48 s | 0.07 / 0.19 / 0.32 s |
| `players()` first page, 7 / 30 / 60 days | 0.44 / 1.80 / 2.81 s | 0.10 / 0.23 / 0.33 s |
| `players()` by session length, 7 / 30 / 60 days | 0.41 / 1.61 / 2.65 s | 0.09 / 0.20 / 0.30 s |

The 3,813 session rows take 0.5 MB; the two new hourly columns about 0.1 MB more. Building the
rows and sessions for all 250k facts took 2.6 s (from 0.8 s: each chunk replays the sessions it
touches).

## Integer times, November 30

Facts layout 2 (`analytics.py`) keeps the client and server times as integer microseconds
(`client_us`, `server_us`) with the ISO text as virtual columns decoded on read, and indexes the
integers; the game moves to it in the background (docs/analytics-pipeline.md). Same 250,081-event
game, `VACUUM INTO` copies (no free pages):

| | Layout 1 (text times) | Layout 2 (integer times) |
| --- | ---: | ---: |
| Facts and their indexes | 163.2 MB, 653 B/event | 136.0 MB, 544 B/event (-17%) |
| Whole database | 373.7 MB, 1,494 B/event | 335.1 MB, 1,340 B/event (-10%) |

Pages, facts read mode, cache off, warm, median of three (same answers):

| Request | Layout 1 | Layout 2 |
| --- | ---: | ---: |
| Overview, 7 / 30 days | 210 / 390 ms | 181 / 364 ms |
| Players, 7 / 30 days | 102 / 223 ms | 88 / 210 ms |
| Events, 7 / 30 days | 53 / 153 ms | 57 / 158 ms |
| Levels, 7 / 30 days | 1.54 / 5.54 s | 1.73 / 6.18 s |

Range tests and per-player order now use the smaller integer indexes. Reading the text costs a
decode per row (about 0.9 µs per value, against 0.04 µs for stored text): Levels read both times
of every history row, which was its 12% here.

Levels now reads the integers instead (`journeys._level_columns`): `client_ts` / `server_ts` in
its rows hold microseconds on layout 2 and text otherwise, and nothing else changes for
`FACTS_TEXT`, layout 1 or the raw events. Each use is exact:

- ordering, ranges and ties compare the integers (integer order is text order for stored
  times); the range start becomes `analytics.bound_us(start)`;
- differences: `session_state.seconds_between` and `journeys._moment` divide microseconds by
  10**6, which is what `timedelta.total_seconds()` / `datetime.timestamp()` compute;
- the shown times (exit, last seen, about one per started level) are written by
  `journeys._time_text` (each day's date once, then fixed-width digits; 0.9 µs against 2.6 µs
  for `text_of_us`);
- the client time in seconds (`ts`) is no longer selected: `level_exits.seconds` works it out
  with `analytics.seconds_of_us` (the Python twin of `seconds_sql`) for the level starts,
  completions and session endings that use it.

Tests compare these with the text on random and edge times and with SQLite itself, and the
answers (tables, features, every group's player records, prepared contributions) were compared
byte for byte with the branch before this change on layout 1 and layout 2 copies of the 250k
game, with and without a dictionary. Same game, fresh process per run, implementations
alternated, median of 3 (30 days: of 6); runs vary by about 2%:

| Levels (all players unless noted) | Layout 1 | Layout 2, decoding | Layout 2, integers |
| --- | ---: | ---: | ---: |
| Live, 7 days | 1.73 s | 1.91 s | 1.73 s |
| Live, 30 days | 5.42 s | 5.95 s | 5.42 s |
| Live, 60 days | 7.76 s | 8.44 s | 7.78 s |
| Live, 30 days, first session | 3.04 s | 3.48 s | 3.03 s |
| Prepared contributions, 30 days | 221 players/s | 205 players/s | 221 players/s |
| Prepared contributions, 60 days | 216 players/s | 201 players/s | 217 players/s |

## Looked at and not done, November 30

Where an event's bytes are on the SDK-shaped game (average stored length): the raw row about 530
(`payload` 415, `event_id` 36, both times 32 each, name 14); the facts row about 380 (`params`
151, `session_id` 36, `event_id` 36, both times 32 each, `device_id` 32); the rest is indexes.

- **Integer IDs in the facts**: integer times are done (below); `event_id` stays text.
- **Facts keyed by the raw row instead of `event_id`** (about 5%): `event_id` is the tie-break
  for events with the same time in about 25 queries, so answers would change.
- **Binary JSON for the facts' parameters** (about 1%): too small for a facts rebuild.
- **Columnar files (Parquet) read with DuckDB.** The range pages that scan many events now read
  the hourly rows; what stays slow (Levels, and Players outside whole-hour ranges) is per-player
  Python, which another engine would not speed up. Moving raw events out of SQLite would move the
  only copy of them, and a second copy beside them makes the data bigger, not smaller.

## Reproducing

```bash
. scripts/_env.sh
.venv/bin/python scripts/benchmark.py generate --shape sdk --events 250000 --days 60 --dir <scratch>
```
