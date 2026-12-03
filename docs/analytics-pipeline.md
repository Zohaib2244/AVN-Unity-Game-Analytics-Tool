# Analytics pipeline: how it is built, and what it measured

This is the implementation record for `docs/analytics-plan.md`: what was built for each part of the
plan, where it deliberately differs from the plan, and the measurements behind the decisions. The
plan's review units map to commits on the `analytics/pipeline` branch.

## 1. Baseline and parity harness

- `scripts/benchmark.py` generates deterministic synthetic games (`tests/synthetic.py`) through the
  real ingest code into a scratch directory it creates itself (it refuses any directory without its
  marker file, so it can never touch real data), and measures every heavy page over 7, 30 and 90
  days. Each measurement runs in a fresh process with the response cache off: once right after
  evicting the database from the operating system's page cache (`posix_fadvise`, no root needed:
  "cold disk"), then warm. It also measures the HTTP path with the cache on (first request after
  start, repeated requests), ingest throughput and latency alone and while another process keeps the
  dashboards busy, query plans, and the facts backfill and its disk cost.
- `tests/reference/` freezes the dashboard query modules as they were before this work.
  `tests/parity.py` asks the reference and the production code about 2,300 questions (Overview in
  three time zones, filter menus, Players with every sort, rules and metrics, Events, mapping
  status, Levels in both scopes with every level's player groups, sorts and last-action filters,
  timelines and player stories, catalog, retention, a funnel) over a fixture that adds what
  generated play doesn't cover: a session whose environment arrives and changes after its events,
  two players sharing a session ID, events exactly on range edges and sharing timestamps, and rows
  written by older versions (no player, a numeric version, no platform, upper-case environment).
  `tests/test_parity.py` requires identical answers in every read mode. `benchmark.py compare` runs
  the same comparison on the large synthetic games.

The synthetic game: about 45 events per player, 15k sessions and 5.5k players per 250k events,
levels up to 40, 30% of players linking an account, 8% on test builds, newer versions sending one
mapped `LEVEL_EVENT`. At 250k events it is 215 MB, close to the largest real game (197 MB for 213k
events).

The capacity run at 10 million events was not executed: it needs about 20 GB of scratch space and
the development machine's disk would be left with less than its 5 GB reserve
(`benchmark.py generate` refuses it and says so). Results are reported for 250k and 1M events.

## 2. Analytics facts

`avn_analytics/analytics.py` adds derived tables to each game's database. Raw events and their
`payload` are never changed.

- `analytics_facts`: one row per event (`event_id` unique) with name, client and server
  timestamps, `user_id`, `device_id`, the player (`coalesce(user_id, device_id)`, a virtual
  generated column, so it costs no space in the table), session, app version, build, country,
  platform, the environment the event itself declared (lower case, or NULL) and the parameters as
  JSON. Columns have no declared type, so values keep the type the JSON had (a numeric version stays
  a number, exactly as `json_extract` returns it). Indexes: client time; player, time, event ID;
  session.
- A trigger on `events` writes each new event's facts in the same statement, so they commit or
  roll back together and an older version of the app (which knows nothing about facts) still
  maintains them. Ingest names its insert columns and takes the accepted count from the insert's
  own row count, which does not include rows the trigger writes.
- Installation is cheap and atomic: it creates the tables and triggers and records the highest
  existing event row in the same transaction, so every event is either older (copied by the
  backfill) or newer (written by the trigger). Older events are copied by `analytics.step()`, 5,000
  per short transaction, with its cursor stored in the same transaction: an interrupted step leaves
  nothing behind, and running again carries on. Then every event's facts are checked to exist
  (missing ones are added) and every fact is compared with what its event says (a wrong one is
  rewritten). Only then is the game's facts `ready`. A cheap audit (two counts) restarts the
  checks if events and facts ever disagree. A layout change is migrated in the background (below);
  nothing is rebuilt at startup.
- Times (layout 2): `client_us` / `server_us` hold whole microseconds since the Unix epoch, and
  `client_ts` / `server_ts` are virtual columns that decode them back to exactly the text
  `models.timestamp()` wrote (UTC, six fractional digits, years 0001 to 9999, floor division before
  1970). Encoding and decoding are plain SQL (`unixepoch`, `datetime`), checked by a round trip: a
  stored time that wouldn't come back identical is kept as its text instead, the virtual column
  passes it through, and a trigger marks the game `irregular_times`. Indexes: `client_us`;
  `(player, client_us, event_id)`; session. Readers range and order on the integers through
  `insights.Source` (`time`, `between()`, `bound()`): `bound()` turns any text bound into the
  smallest microseconds whose text is at least that bound, so the integer test keeps exactly the
  events the text test kept. A game with irregular times, or still on layout 1, is read as
  `FACTS_TEXT` (the same SQL on the text columns), and the hourly totals aren't used for it.
  Verification compares both the integers and the decoded text with the raw events.
- What the facts don't store: the session's environment, environment fixes and the dictionary.
  Those are applied when facts are read, so a late `session_start`, a new fix or a mapping edit
  changes old answers at once.
- `python -m avn_analytics.analytics status|prepare [--game ID] [--dry-run]` reports or runs the
  backfill by hand; normally the analytics worker does it.

### Changing the layout: a background migration

Bumping `analytics.SCHEMA_VERSION` used to drop and rebuild every game's facts inside the startup
transaction, which held the write lock long enough on a big game that the other services gave up
(a live deploy failed on it) and pages fell back to raw JSON until the rebuild ended. Now:

1. `install()` (every service, at startup) sees meta `layout` older than `SCHEMA_VERSION` and only
   creates an empty `analytics_facts_next` in the new layout (its index names carry the layout, so
   both tables can exist), a trigger that writes every newly stored event into it as well, and the
   event row boundary; 13 ms on a 250k-event game. Several services starting at once wait for the
   lock and find it done. The current facts stay in place, `ready` and read as before. A game with
   no facts yet, or no events, gets the new layout at once.
2. The worker (`materialize.py`, through `analytics.step` → `migrate_step`) fills the next table in
   short transactions exactly like a first backfill: copy the events up to the boundary, check that
   every event has a row (coverage), check every row against its event (values). While the current
   facts are ready, its turns alternate between the migration and its usual work, so derived
   summaries keep catching up. A failed or interrupted step leaves nothing behind and carries on.
3. Swap, one short transaction: drop every trigger on or naming either table (ALTER TABLE RENAME
   rewrites trigger bodies to the new name and moves triggers with their table, so the old events
   trigger would otherwise go on filling the renamed old table), rename `analytics_facts` to
   `analytics_facts_old` and `analytics_facts_next` to `analytics_facts`, create the layout's
   triggers again, and record the new `layout`, `installed_at` and `ready_at`. The derived tables
   then rebuild on their own. Registered summaries find their triggers gone and the facts'
   generation changed. Prepared answers' fingerprints include `ready_at`.
4. The old table is emptied 20,000 rows per transaction and dropped once empty, so no single
   commit frees a whole table's pages. Freed pages stay in the file for new rows (the file grows by
   about one facts table at the peak; `storage_report --compact` gives it back).

Readers pick their SQL per read from meta (`insights.read_source`): until the swap the old
layout's (text times), after it the new one's. The new layout keeps `client_ts`/`server_ts`, so
text SQL that meets the new table across a swap is still right, only slower. `cleanup.delete`
removes facts from both tables (`analytics.delete_facts`). Meta `schema_version` stays "1": a
release from before layout 2 rebuilds at startup whenever it differs, and can still read layout 2,
so rolling back starts no rebuild (the real layout is meta `layout`). `python -m
avn_analytics.analytics status` shows the migration's phase and progress; `prepare` finishes it.

On a copy of the 250,081-event synthetic game (tmpfs): 12.4 s in 91 steps; backfill 51 steps
(worst transaction 150 ms), coverage 13 (49 ms), values 13 (270 ms), swap 3 ms, emptying the old
table 13 steps (203 ms). Rebuilding the hourly and event totals afterwards: 7.6 s. Every
dashboard answer was the same before and after (`tests/test_parity.py` also runs the frozen
reference on layout-1 facts and after migrating them; `tests/test_facts_migration.py`).

Measured (synthetic games, compacted databases):

| Events | Without facts | With facts | Growth | Backfill + checks |
| --- | --- | --- | --- | --- |
| 30k | 25.0 MB | 38.4 MB | 54% | 0.8 s |
| 250k | 208 MB | 321 MB | 54% | 14.2 s (backfill 11.6, checks 2.6) |

The plan's earlier 24% estimate was for typed columns added to the events table itself; this
separate table repeats the event ID and timestamps and has its own indexes, so it costs more.

## 3. Facts reads and the Levels reducer

`AVN_ANALYTICS_READ_MODE=facts` selects plain facts for complete games, with the raw path for an
incomplete game. The reducer reads each player's ordered history once and shares event decoding and
label interpretation between the table and player groups. Both read modes match the frozen reference
across the parity matrix, including historical context, exact time samples, session environment,
time zones, anonymous events and the existing request-size errors.

On the 250k synthetic game, warm 30-day facts computation took 0.78 s for Overview, 1.17 s for Levels,
1.23 s for first-session Levels, and 0.43 s for Players. Cold disk and empty application cache are
separate measurements; the first facts Overview read after disk eviction took 3.06 s. These are
local measurements, not predictions for a particular deployment.

### Adding a derived summary

The existing examples are `event_stats.py` (all-time totals and distinct player pairs),
`activity.py` (hourly counts and replayed session rows) and `event_days.py` (player-day event
counts and sums, see below). `summaries.py` owns their lifecycle.

1. Define a `Summary` with a stable name, its own `VERSION`, the owned table names, and SQL
   to create them and their indexes. Register the module in `summaries.registered()`. It
   exports `SUMMARY` and `catch_up = SUMMARY.catch_up`. Storage installs registered summaries,
   and the worker gives one backlogged summary a turn of up to `summaries.TURN_SECONDS`
   (each chunk its own short transaction), taking summaries in turn so a long rebuild can't
   starve the others; a summary whose catch-up raises is logged and skipped. Summary versions
   are independent of the facts `SCHEMA_VERSION`.
2. Implement `add(connection, low_id, high_id)` for facts `low_id < id <= high_id`. If a late
   fact changes an entire session, attempt or other unit, supply `redo` with the same arguments.
   It replays touched units from their facts through `high_id`. Keep each batch small. The
   writer commits changes and `through` together, so a failed batch can be retried. Store the
   values the game sent, then apply mappings, environment fixes and other filters at read time.
3. Facts DELETE and UPDATE mark a summary stale. Missing triggers or tables, a version change or
   a new facts `installed_at` (fresh install, layout swap) also invalidate its cursor. An audit
   repair (`ready_at` reset and set again) does not: repairs add facts above the cursor or fire
   the stale trigger. Refresh clears unusable rows in bounded batches
   before replaying facts. Use the optional `reset(connection, limit)` for extra cleanup beyond
   the listed tables. It returns the number of rows removed, at most `limit`, and returns zero
   when finished. Existing event and activity totals adopt the new metadata in place.
   [Raw retention](database-health.md#raw-event-retention) preserves a usable cursor only
   after verifying that the summary already counted every archived fact. The worker rebuilds
   summaries in bounded turns using verified archive parts staged in SQLite. A facts layout
   migration for an archived game waits for an offline full-history restore.
4. Use `with SUMMARY.read(connection) as through:` to read both the kept rows and facts with
   `id > through` in one snapshot. If eligibility itself depends on database state, use
   `summaries.reading(connection, cursor)` with a callback that checks eligibility and returns
   the cursor. Consume the rows inside the snapshot. When the cursor is `None` or the query
   cannot be answered exactly, use the existing live path. For an environment switch, add a
   boolean `Settings` field, set `Summary.setting` to its name, and check `SUMMARY.enabled`
   before reading. `SUMMARY.refreshed(storage, game_id)` respects that setting. The worker continues to prepare summaries so they can be enabled again.
5. Use `tests/summary_parity.py::assert_summary_parity` with synthetic data and the existing
   live answer as the reference. It checks nothing kept, a partial cursor, all kept, new facts
   in the live tail, deletion with a stale cursor, and the rebuilt answer.

### Player-day event rows

`event_days.py` keeps `player_day_events`: for each event name, UTC day, player, app version, build,
country, platform and reported environment, one row with the number of events, the first and last
time (integer microseconds) and the sums the readers use. The few parameters the readers group or
filter by are part of the key (`event_days.KEYS`, each only for the event names that send it); the
numeric ones the readers add up are sums (`event_days.SUMS`). Both lists are in one place, so
keeping another parameter is a one-line change plus a `VERSION` bump. A parameter with unbounded
distinct values (ids, free text) is not a key: it would give one row per event.

Rows are stored as sent. An event that reports no environment keeps its session id in the key so
the session's environment (and a later environment fix) still applies at read time, exactly as it
does on the facts. Absent parameters are stored as the empty blob `x''` (a primary key cannot hold
NULL) and read back as NULL.

`event_days.scoped()` builds, in one snapshot (`summaries.reading`), the rows a reader needs: the
kept rows for the whole UTC days in the range up to the cursor, the facts newer than the cursor in
those days, and the two edge ranges of a range that does not start or end at midnight, read from
the facts with the same expressions. Readers weight each row by its `events` and take distinct
players from the player column. It answers `None` (the reader uses the facts) when the setting
`AVN_EVENT_DAY_ROLLUP` is off, the cursor is unusable (never built, stale after a deletion), the
cursor is at 0 or more than `summaries.REFRESH_ROWS` facts behind the newest (after a deploy, a
version bump, a layout swap or a deletion: the facts newer than the rows would all go through the
wide GROUP BY, which is slower than the reader's own path, so the facts are read until the worker
has caught up), or the range holds no whole day. Float sums of row sums differ from sums of events in the last digits; the
parity tests compare floats to nine places.

Ads revenue is only partly served by the rows: money, groups, banner sums and active players come
from the kept rows or the hourly rows, but shown/paid counts distinct `AD_ID`, which the rows do
not hold, so that part still scans the range's ad events in the facts (a narrow read, not every
event).

Questions the rows cannot answer exactly stay on the facts: medians, distinct ad ids, per-session
counts, attempt joins, parameters that are not kept and the shapes of `count_events` that need a
raw value. The readers say so in a comment where they fall back.

### Player rows

`player_lifetime.py` keeps three tables beside the facts (summary name `players`, switch
`AVN_PLAYER_ROLLUP`): `player_summary` (one row per player), `player_days` (per player, UTC day and
the context it was sent in) and `player_values` (distinct attribution and ad parameter values).
They hold what the game sent; the environment fix (an event's own, else its session's, else the
platform's), the viewer's time zone and every filter are applied when a page reads them, so a
setting change never needs a rebuild. A chunk of new facts merges into a summary row with min, max
and sum, or by the earliest event by (time, id), so a late event lands correctly. `player_days`
rows are appended per chunk and added up by every read.

Readers on the rows: retention and version comparison (cohort starts), churn risk, Acquisition and
LTV, Ad impact, Who stays, Players chips, chip options and group counts, player-group first-seen
and the install-source segment conditions. Each reads the kept rows plus the facts newer than the
cursor in one snapshot (`player_lifetime.reading`). Where it can't be exact it uses the live path:

- A viewer offset that is not a whole number of hours (day boundaries would split a UTC hour) and
  session starts mapped by the dictionary (retention).
- Players with more than one `first_open` (cohort pages filter on the first one, which the row keeps
  as one record, so those players are read from their facts).
- A tail larger than `TAIL_LIMIT` facts or `MAX_TAIL_PLAYERS` players, a stale or missing cursor,
  irregular times, a layout older than 2, or the switch off.

One snapshot. A segment answered from the kept rows needs the cursor the rows are exact up to,
and the rows and the facts newer than the cursor must come from one snapshot: a chunk the worker
keeps in between would be counted twice from the facts above the old cursor (sums), or a rebuild
would clear the rows being read. `insights.read_source` therefore sets `Source.players_through`
only on a connection with a transaction open (inside `summaries.reading`), and `insights.pinned`
re-reads it there (`scope_events`, `player_table` and the group counts do, in the cursor callback
of their own read). Outside a transaction a segment reads the facts. `Source.players_kept` only says
the rows may be used (the setting is on, facts are read); the readers of `player_reads.py` open
their own snapshot and go by it. `insights.rolled(source)` gives the hourly rows the same cursor,
and a segment on the hourly rows without one raises instead of answering from columns they lack.
`AVN_ANALYTICS_READ_MODE=legacy` switches every use of the kept rows off, like the other summaries.

Money at a threshold. The kept `earned` is merged from per-chunk sums and a live one is a single
`sum()`, which can differ in the last binary digit (1.3900000000000001 against 1.39). Wherever a
sum meets a threshold, on the kept rows and on the facts alike (earned chips and segments, paid
back), the sum and the threshold are compared at USD micro, six decimals (`segments.money`,
`segments.money_sql`); displayed money rounds the same way first. Money has no finer meaning, so a
player is never moved across a threshold by the order the cents were added in.

Not moved (still read the events): the device tables of Who stays, distinct ad ids in Ad impact, value
sorts on Players, the `level` and `country` sorts of `find_players`, and the early-window raw scans of
churn. Sums of money can differ from the live path by float order (about 1e-12).

Measured on a synthetic 700,000-event game (about 90 days, `scripts/benchmark.py generate --shape
players`), warm, best of two, seconds, `AVN_PLAYER_ROLLUP=false` then default, for 7 / 30 / 60 days:

| page | before | after |
| --- | --- | --- |
| retention | 0.84 / 0.96 / 1.06 | 0.05 / 0.19 / 0.36 |
| churn risk | 6.55 / 6.56 / 6.50 | 2.92 / 2.89 / 2.92 |
| Acquisition | 0.56 / 1.63 / 2.70 | 0.09 / 0.14 / 0.20 |
| LTV | 0.58 / 1.68 / 2.84 | 0.10 / 0.19 / 0.31 |
| Who stays | 0.12 / 2.27 / 4.07 | 0.01 (an empty answer: too few players) / 1.28 / 2.26 |
| Ad impact | 0.21 / 1.00 / 1.81 | 0.11 / 0.39 / 0.66 |
| Overview, install-source segment | 1.54 / 2.83 / 3.64 | 0.26 / 0.51 / 0.70 |
| Players, install-source segment | 1.43 / 3.38 / 5.08 | 0.23 / 0.45 / 0.66 |
| chip options | 1.65 / 1.61 / 1.64 | 0.01 / 0.01 / 0.01 |
| chip members | 0.23 / 0.22 / 0.22 | 0.01 / 0.01 / 0.01 |

Building the three tables for that game took 39 s and grew the database by about 5%. The `docs/scale/`
run log belongs to the scale plan's owner and was not edited here.

### Levels

`level_rows.py` keeps each player's level-start blocks in client time and event ID order.
The unique block key also includes the descending fact ID so two archived deliveries can
share the same client timestamp and event ID. An hour or reported-envelope change splits a
block, as does the event or byte limit. Activity before the
first start is kept because it may become a start under a new mapping or supply context for a
later exit. Blocks retain the parameters as sent, including state, attempt ID and ordinal,
result values and the signals that explain the end of a session. The dictionary can interpret
any event, so physical block boundaries do not decide which events count as a level start.

The worker locates the affected block for each new fact and keeps its neighboring boundaries.
During a rebuild and incremental catch-up, each transaction groups changes by block and
can advance by a smaller ID prefix to stay within the rewrite budget. The budget accounts for
the incoming facts, affected blocks, and small cached player contributions. After the cursor
is usable the worker leaves up to `CATCH_UP_ROWS` newer facts for reads to count live.

Each block keeps its original events as zlib-compressed JSON in the last column. For count
reads it also keeps two plain JSON projections. The selected projection carries level
moments, feature keys, and ordered caption counts. The unselected projection retains the
level moments and the session, version and last-feature reset evidence needed for transitions.
SQLite selects the projection using the requested dimensions and range. The reader parses the
selected projections once per player. The timeline index seeks to the start of the range,
with separate indexed probes for earlier activity and any next-level availability the range
has left unanswered (`level_attempt_starts`).

The projections carry a fingerprint of the dictionary's `canonical`, `labels` and `hidden`
settings (`decoded_as`). The count reader uses them when every kept row carries the current
fingerprint. During dictionary catch-up the reader interprets the original events using the
current mappings and labels. The worker re-interprets the blocks and updates their indexed
starts in bounded transactions of at most `REDECODE_BLOCKS` blocks from one player, whenever the
backlog of new facts is under `CATCH_UP_ROWS`. Player lists read the original events of
kept players with an interpreted start of the requested level or the next one in the range.
Environment corrections and segment membership use the same snapshot as the kept rows and tail.
After archival, explicit player lists remain usable. Event-based segments can need archived
lifetime events and return the standard unavailable answer.

For a player within the block, event, and byte limits the worker also keeps that player's whole
contribution to the level table and features (`level_player_parts`, worked out from the compact
blocks, zlib-compressed, with the same fingerprint). A count-only read in "all" scope adds it as
it is when every one of the player's blocks lies inside the range and passes the filters, the
player has no newer facts, and returners are not excluded; otherwise it reduces the blocks.

Count reads merge newer facts with the kept inputs in client time and event ID order. They
decode the original events only for blocks that cross a range edge or intersect a newer fact,
where the exact event order can split a caption run or change an attempt. Archived receipt keys
use `(event_id, server_us)`. A redelivery with a different receive time contributes a separate
fact. A live redelivery with the same receive time replaces its archived copy. Reads use the
full-history identity check for that case until catch-up. Player lists and reads during
dictionary catch-up also use live histories for players with newer facts. Player lists
compute captions and session endings for the requested level. The SDK attempt tools
(`level_attempts.py`, `level_difficulty.py`) and Where it breaks read the facts. Where it
breaks uses the per-day event summary for launches and ads.

The Levels version 12 upgrade discards the old Levels summary, including any progress from a
v10 or v11 rebuild in flight. The worker rebuilds an unusable cursor even on a quiet game.
It clears the old summary in batches and advances by at most `CHUNK_ROWS` (1,500) fact IDs
per transaction, subject to the rewrite budget. Reads on games with local history use the
facts fallback until the new cursor is within `MAX_BEHIND`.
On a synthetic game with 1.68 million kept facts, the rebuild took 101 seconds of continuous
worker time, with 37 ms median and 117 ms maximum chunk transactions.
Games with archived facts first stage archived history in bounded worker turns, and Levels
can report that it is catching up during that work. The focused benchmark reproduces the
rebuild and compares both report filters against the same synthetic facts.
[`scripts/benchmark_levels.py`](../scripts/benchmark_levels.py)

The kept path reads a whole range without the `AVN_MAX_SCAN_EVENTS` cap: it never sets
`too_many`, so Levels never answers "too many events in this range" or "too much player
history" from it. That cap and its 400 warnings apply only when the original queries answer:
legacy reads, older layouts, irregular times, an empty or invalid cursor, a summary more than
`MAX_BEHIND` facts behind the newest fact (replaying every changed player would be unbounded)
and `AVN_LEVEL_ROLLUP=false`. The parallel scan remains available on that path.

### Tiers of questions, and the bounded fallback

Every NutBot / MCP question belongs to one of three tiers (the scale plan, `docs/scale/PLAN.md`):

1. **Summaries.** Answered from small kept rows (`activity`, `activity_sessions`, `event_stats`
   and the summaries that join them): cost depends on the days, players and levels shown, not on
   how long the game has collected.
2. **One player.** The `(player, client_us, event_id)` index: cheap whatever the game's size.
3. **Bounded fallback.** Questions with no summary that need ordered raw facts across many
   players: `run_funnel`, `get_journeys`, `list_journey_players`, `get_behaviour`,
   `compare_player_groups`, and, only when the question asks for it, `count_events` (a parameter
   test, a parameter, or grouping by one), `find_players` (conditions, metrics, search, or a
   `campaign`, `earned`, `paid_back` sort) and `compare_cohorts` (conditions or search);
   `compare_player` reads the kept player table, so only its time and its sample are bounded. `avn_analytics/bounded.py` keeps them honest. The tool layer (`nutbot.py`
   `_answer_tool`, which MCP shares) calls it; pages keep their own HTTP behaviour.
   - **Range:** cut to the last `AVN_FREEFORM_MAX_DAYS` days (default 90). The answer carries
     `range_cut` (asked, used, why).
   - **Time:** the work runs under a read budget of its own (`bounded.budget`): a child of the
     caller's (the MCP request or NutBot tool call), sharing its "nobody waits" signal and
     counting its SQLite steps into the caller's, and ending a margin before it (the smaller of
     2 s and a tenth of what is left), so the honest answer is sent while the caller's budget is
     unspent. It is checked again after the work, because SQLite can interrupt a statement but
     not a Python loop (the replay loops use `readbudget.ticked`).
   - **Size:** the existing caps (`AVN_MAX_SCAN_EVENTS`, "Too many players", "Too much player
     history") are turned from 400 errors into an answer, as is a spent budget:
     `{"available": false, "reason": ..., "hint": "Narrow the date range to N days or fewer, or
     add a filter ..."}`. It is not a tool error, so the agent passes it on in words. The usage
     log records the call's outcome as `timeout` or `too_many`.
   - **Samples are stated and fair.** `compare_cohorts` and `compare_player` list the 500 players
     with the most events when at most 500 match (unchanged). With more they use a random sample
     instead of the heaviest players: the players whose id hash is below a threshold
     (`bounded.player_hash`, about 1 in N players), stated as `sampled`, `sample_size`,
     `players_in_range` and `how_chosen`. The same data gives the same sample, and as the crowd
     grows the smaller sample is part of the earlier one. `compare_player` reads the asked
     player's own row exactly and ranks it against the sample. The sampled read stays on the kept
     player table when the plain read is. `get_behaviour` does the same for its sequences (pairs,
     triples, loops) once the range holds more than 300,000 events (`sequences_sample`), instead
     of the first 300,000 rows by player id; its other numbers always count everyone.
   - `find_players` sorted by `campaign`, `earned` or `paid_back` reads each matching player's
     history, so it answers `available: false` when more than `bounded.MAX_VALUE_SORT_PLAYERS`
     (20,000) players match.

   A new tool that needs ordered raw facts is added to `bounded.ALWAYS` (or to `SOMETIMES` with a
   rule in `bounded.freeform`); its description then tells the agent about `range_cut` and
   `available: false`. The agent's guidance is in `nutbot_skills/core.md`.

## 4. Worker and persistent controls

`python -m avn_analytics.materialize` is the separate Compose `worker` service. Its container has a
512 MB memory limit, 0.5 CPU, no published ports and no Docker socket. It supervises one game at a
time, rotates between games, and uses an expiring worker claim. Backfill commits in small
batches. SQL progress callbacks notice Stop during copying.

Between turns the worker rests for `AVN_WORKER_REST_MS` (100 ms by default), then checks each
game's WAL and the registry's WAL. A checkpoint is due every `AVN_WAL_CHECKPOINT_SECONDS` (300),
or sooner if the WAL exceeds `AVN_WAL_CHECKPOINT_MB` (256 MiB). The worker first runs
`PASSIVE` checkpoints, which copy the log into the database without blocking writers, while they
make progress (for up to 2 s). `RESTART` and then `TRUNCATE` hold the write lock while they copy,
and ingest waits only a few seconds for it, so they run (with a 250 ms busy timeout) only when at
most 1,000 pages are left to copy (`walguard.RESTART_PAGES`). A blocked checkpoint logs the busy
flag, pages in the log, pages checkpointed and the database's last worker job. It is tried again
after 5 s, then 10, 20, 40 and every 60 s while it stays blocked; a success starts that over.
A game's `TRUNCATE` that gets through is recorded as its last full checkpoint
(`db_health.record_checkpoint`, shown on the Status page).
A database connection open for `AVN_LONG_READ_SECONDS` (60) is logged once with its route, tool
name or opening stack. This measures how long the **connection** has been open, not how long a
read transaction has held its snapshot: a pooled or idle connection that is open but not reading
is logged too, and does not hold back a checkpoint. Treat the log as a pointer to look at.

`AVN_WORKER_SNAPSHOT_SECONDS` caps individual worker snapshots at 30 seconds by default.

A facts audit (`analytics.audit`, two `count(*)`) cut
off by the cap is logged and skipped. The rest of that turn still runs, and the audit is tried
again after `AUDIT_SECONDS`.

NutBot's MCP tools use the same `AVN_READ_DEADLINE_SECONDS` budget as dashboard and external
MCP reads. A tool also checks the answer's deadline and stops at its next budget check when the
answer ends. The checks cover SQLite statements, Python replays and parallel scan processes.
A tool that changes something (`nutbot.WRITING_TOOLS`: saving, labelling, proposal cards,
dashboard buttons) is not checked again once its handler has returned, so its change is never
reported as a failure the agent would repeat.

Global admins see Settings → Analytics processing. The desired state and revision are durable in
the registry, separate from the acknowledged state and heartbeat. Stop remains stored over restarts;
changing the installation default cannot override it. Missing/exited/expired workers show
Unavailable. Start persists a request without claiming an absent process has started. Start/Stop
changes are audited; team leads and members cannot inspect or change global jobs. Game readers get
only a scoped paused hint for slow-load feedback. Errors survive a supervisor restart and remain
visible until the game completes a successful turn. Other games can continue.

The lifecycle tests cover Stop during backfill, ingestion while stopped,
resume, rapid controls, lost heartbeat, two workers, per-game errors and persisted Off.
The Settings controls were exercised in a browser at desktop and 390px width in both themes;
Start reached Running, Stop reached Stopped, keyboard focus survived status updates and writes,
touch targets were 44px and the phone page had no horizontal overflow.

## 5. Retired prepared views

Set `AVN_ANALYTICS_READ_MODE=facts` in `.env` before deploying this release if you used
`prepared`. A leftover `prepared` setting uses `facts` and logs one warning per process.
Once a game catches up, the worker clears published and staged answers in one transaction
before deleting child rows in bounded batches. It drops empty tables in dependency order.
Startup leaves retired views alone. SQLite reuses the freed pages. The session-change log
and its two triggers remain for one release so rollback can still read them.

### Ingest cost is above the target

The extra facts/index writes have a measurable cost. In repeated 10-second local runs, baseline
p95 was 26.8/23.7/31.0 ms (alone / with dashboards / alone again); facts p95 was
40.1/38.7/45.7 ms. Every accepted event and duplicate acknowledgement reconciled exactly. An earlier
20-second run also exceeded the plan's 20% regression target. These runs share a development host
and are not a controlled production qualification; the target is **not met by the available
measurements**. The 54% disk expansion and this write cost must be reviewed before rollout.

## Deliberate differences from the plan

- SQL triggers maintain facts atomically, including writes by older binaries,
  instead of duplicating extraction logic in Python ingest. Raw insertion still determines
  accepted/duplicate counts. A failed statement rolls back raw events and facts together.
- Memory and query limits produce explicit fallback rather than growing worker memory to satisfy
  an arbitrarily large query. Ten-million-event capacity and higher sustained ingest rates still need
  qualification on a larger isolated benchmark host.

## 6. ClickHouse decision: defer a production backend

Because the ingest cost missed its target, `scripts/benchmark_clickhouse.py` performs a bounded
engine feasibility probe against the same marked 250k fixture. It runs a pinned ClickHouse image
(`26.9.19.9`, digest recorded in the script) with no network, 512 MB RAM and 0.5 CPU. It exports only
synthetic facts into an owned temporary directory, repeats 5% of rows as retries, and verifies exact
event/player counts, an interpolated exact duration median, and `(client_ts,event_id)` ordering.

The probe passed: 250,013 unique events, 5,518 players and median duration 535.9 s matched SQLite.
The exact aggregate took 207 ms and the first-events query 131 ms; export, container startup, load,
retries and queries together took 5.84 s. The reported 82.3 MB scratch footprint includes exported
JSON as well as the engine files; it is not a production storage estimate.

The prototype uses `ReplacingMergeTree` with `FINAL` for correct retry counts before background
merges. Background deduplication alone is insufficient, as described in the
[official ReplacingMergeTree guide](https://clickhouse.com/docs/concepts/features/operations/update/replacing-merge-tree).
This checks engine feasibility, not full AVN endpoint parity. It does not establish server idle
memory, durable SQLite-to-ClickHouse delivery, history-aware Levels, correction/mapping rebuilds,
crash replay, authorization integration or operating effort at 10M events. Those are adoption gates,
not properties inferred from a fast count.

Switching engines would still require a durable delivery boundary and the same player reducer.
Review the measured write cost before rollout; run a full isolated backend comparison if the agreed ingestion or
larger-capacity workload makes it unacceptable. The probe is retained to make that decision
reproducible; this branch adds no ClickHouse dependency or service to the application.

## Reproducing the probes

Use an empty scratch location outside any real data directory. The generation command refuses a
nonempty destination and checks its disk reserve; later commands require its synthetic marker.

```bash
. scripts/_env.sh
.venv/bin/python scripts/benchmark.py generate --events 250000 --dir /tmp/avn-synthetic-benchmark
.venv/bin/python scripts/benchmark.py facts --dir /tmp/avn-synthetic-benchmark
.venv/bin/python scripts/benchmark.py measure --mode facts --dir /tmp/avn-synthetic-benchmark
```

The optional ClickHouse engine probe requires Docker and the pinned image in its script. It uses
an owned scratch directory, no network in the container, and no application/deployment mounts.
Benchmark reports are synthetic evidence, not commands to run against a deployed data directory.

The facts CLI's `status` and `prepare --dry-run` use read-only SQLite connections, including when
analytics tables have not been installed. They do not initialize a missing data directory or schema.
Regression tests verify unchanged database hashes on an older synthetic installation.

## Dashboard read performance

New configurations default to `facts`; existing explicit `legacy` settings still take precedence.
Facts are used only after backfill and verification, with raw-event fallback for incomplete games.
Browser analytics remain fresh for 30 seconds; dictionary and saved funnel/group lists use five
minutes. Writes invalidate affected game reads, with isolated invalidation for keys, saved
funnels/groups and chat history. Global/access changes retain broad invalidation. Uncertain write
failures also reconcile affected reads because the server may already have committed.
Other browsers see configuration changes when their freshness window expires.

Use `scripts/benchmark.py` with a synthetic scratch directory to compare cold and repeated
reads and inspect query plans before adding indexes. Never run synthetic generation on a real
data directory. Longer cache windows improve reuse, not the first computation.

For a slow Levels request, `scripts/profile_levels.py` profiles one cold calculation with the
same inclusive dates, version, scope and time-zone offset as the browser. Run it through the
admin container's Python as shown in its module docstring. It opens databases with `mode=ro`,
does not initialize storage, prints aggregate counts and function
timings rather than event payloads, and stops after 90 seconds by default. A partial profile is
still useful. `--timing-only` measures without profiler overhead; distinguish that calculation
time from HTTP response encoding and browser rendering. This is an owner diagnostic, not part
of the worker or a command to run automatically against a real data directory.

SDK-heavy workloads need different coverage from the short synthetic player histories above:
sequence numbers, ad IDs and changing snapshots can make every raw parameter payload unique.
Levels caches interpretation and caption inputs separately, preserves explicit mapping/template
inputs and parameter order, and bounds the caches. Scalar interpretation keys avoid a JSON
serialization per lookup. Live scans retain the events needed to render player-list captions but
format those captions only for the requested page; the table and all player groups still share
one history scan. Worker details retain eagerly rendered captions in their compact indexed store.
Python reduction and cache waits observe the dashboard read budget as well as SQLite statements.

The long-level capacity regression and its reproducible measurements are documented in
[`levels-performance.md`](levels-performance.md). It covers thousands of levels, changing SDK
metadata, constrained worker memory/CPU, exact parity, and refresh after new events.

The facts audit compares raw and derived row counts in one SQLite statement. Two separate reads
can straddle an ingest commit, falsely flag complete facts as incomplete, and trigger unnecessary
verification and raw-event fallback. This race has a concurrent-ingest regression test.

Workspace startup reads registry metadata through `/v1/overview?totals=false` before fetching
workspace totals separately. Counting a busy game cannot block the shell or game navigation.
Until those totals arrive, Home and Status show loading states; an error stays local to those
totals with Retry. Daily workspace counts share a two-day event scope and use verified facts
when available, while raw events remain authoritative.

### Session, journey and all-history reads

- Sessions reads kept closure inputs and play seconds when the filtered hourly counts cover
  every fact of a single-player session and the live tail has no event for it. It reads the
  boundary and watched facts for version, launch, background, return and end detail. Partial
  sessions, sessions with multiple starts or ends, fractional-hour range bounds and segments
  use the complete bounded replay. Multiple starts or ends can make the result depend on the
  replay's order. Delivery is absent from facts, so the read restricts the range and filters
  on facts before looking up only that envelope field by event ID. When ingest tallies cover
  the delivery counts, only session ends need the lookup.
- Funnel and Journeys select verified facts in the requested time range. Their cap checks and
  replays share a snapshot. The Journeys overview and its player drill-down share the same
  short-lived flow result for the dates, steps and filters.
- Environment fixes, deletion-by-version statistics and the event detail version table group
  the hourly rows and the live tail. Distinct players are deduplicated across rows. Session
  environments and fixes are evaluated against current settings. Mappings lists the recorded
  versions from event totals. The workspace-wide count sums kept event counts plus new facts.
- Saved player group counts use hourly rows for the population and for lifetime conditions
  based on event counts without parameter predicates, days, sessions and first or last seen.
  Parameter tests, lengths or sums requiring other inputs, and cost and churn resolution keep
  the existing paths. Chip options need distinct players per combination of parameter values.
  The catalog used by `list_events` and `get_game_setup` needs per-range frequencies of distinct
  parameter values. The existing summaries lack those inputs, so the tools retain their range
  catalog query. The setup tool's app version table uses the same summary as `/versions`.
