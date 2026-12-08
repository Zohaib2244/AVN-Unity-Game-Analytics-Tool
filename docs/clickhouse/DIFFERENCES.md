# Where the ClickHouse read layer answers differently, and why

Status: **v0.2.0 frozen-answer contract**. SQLite readers and migration switches are removed.
`tests/test_ch_*.py` compares ClickHouse answers with frozen SQLite outputs in ten
`tests/golden/*.json` files, using the deterministic input in `games.jsonl.gz`, the `differences`
helper and the same settled normalisers. These fixtures preserve all intentional differences
below without executing the removed implementation.

Each entry says what differs, which answer is affected, and why it is left that way. The tests pin
every entry (a change in either direction fails them), so a new difference can't appear unnoticed.

## Filters, rules and conditions (`ch/filters.py`)

### Decimal text of numbers

A parameter sent as a number is stored as its JSON text (`0.30000000000000004`, `1e+20`). SQLite
turned the number back into text with 15 significant digits (`0.3`, `1.0e+20`) whenever a rule
compared text: "equals", "does not equal" and "contains" of player rules (`rules.py`) and of
condition trees (`conditions.py`), and segment values (`segments.py`).

- Affected: only numbers with more than 15 significant digits, or written with an exponent. The
  SDK sends floats as C# formats them (at most 15–17 digits); level numbers, counts, prices and
  revenues with a few decimals read the same either way.
- Why: ClickHouse keeps what the game sent. Rebuilding SQLite's 15-digit text in SQL would make
  the rule match a value the game never sent; the numeric comparisons (>, <, and "equals" with a
  number) are unchanged and exact.
- Pinned by: `KNOWN` in `tests/test_ch_filters.py`.

### Events without a player never pass a segment

SQLite's `player NOT IN (...)` let an event with no `user_id` and no `device_id` through a
"never did" segment when nobody at all had done the thing (`NULL NOT IN (empty set)` is true in
SQL). ClickHouse keeps such events out of every segment.

- Affected: only rows stored before user/device IDs were required (the ingest API has refused
  events without either since the first release), and only under a "never did" segment.
- Why: a segment is a statement about players; an event without one belongs to no segment.

### Envelope values that were numbers

Before the API checked types, an old row could carry a number where text is expected
(`"app_version": 7`). SQLite compared that number with the filter's text `'7'` and never matched;
ClickHouse stores it as the text `7`, so the filter "app version 7" now selects it.

- Affected: legacy rows only (the parity fixture has one).

### Funnel step numbers

A funnel step compares numbers as Python's `float()` read them (`insights.matches`). The SQL
version reads the same decimal forms (`7`, ` 7 `, `+5`, `1e3`, `.5`, `inf`, `nan`), but not
Python's underscore spelling (`1_000`), which no SDK sends; such a value is compared as text.

### Booleans

`true` / `false` parameters can't be sent (the API accepts only text and numbers), so the builder
does not treat them as numbers the way SQLite's JSON functions did (`true` = 1).

## Sessions (`ch/sessions.py`)

Every session's state, outcome, length and time away, `session_report.playtime` and the session
numbers of the Sessions page (`session_report.report` without the delivery and data-quality
tables, which read the ingest records and move with that page in phase 5) are identical on the
test games, including a crafted game with every end rule (several ends, `seq` ordering, final and
background reasons, returns inside and beyond the timeout, launches after a background exit).

### `seq` sent as text

SessionState only counts a `seq` sent as a number. The SQL reads `seq` from its text on every
event (reading each event's raw envelope for the value's type would cost a full read of the
biggest column), so a `seq` sent as text that is a number (`"7"`) counts too. The SDK always
sends it as a number.

### Ties in replay order

Where SessionState depended on the order it met events (the last event's player, version and
platform; which of two ends with the same `seq`, or two ends without `seq` at the same client
time, counts; the order of sums and of ties in "most common" lists), SQLite's order was the
facts' insertion order among events with the same client time. ClickHouse uses the event ID
there (the events table's own order). Only events that share a client time to the microsecond
can be affected, and only when their order changes the answer: the synthetic games send such
events and every answer still matches.

## Levels (`ch/levels.py`)

Every event's level moment (`stories.Labeler.level_info`, under the game's dictionary and under a
crafted one with version rules, a non-level rule first, numbers that are missing, text or
fractions, and case-insensitive parameter names), the attempt blocks and the ATTEMPT_ID answers
(`level_attempts.attempts` / `designs`, every result, choices, attempt ads, moves, banner money,
flags, designs and reasons sent as text and as numbers, a range that cuts through tries) are
identical on the test games, except:

### Attempt blocks have no size limit

`level_rows` also cuts a block after 512 events or 256 KiB of parameters. Those limits only keep
SQLite rows small; the blocks here are worked out when asked, so a long run of events between
two level starts in one hour stays one block. No block in the test games reaches the limits.

### Designs used equally often

The "most-used designs" list of a level (`level_ids`, at most five) is sorted by use. SQLite
left designs used equally often in no set order (and so could cut a different one at the fifth
place); ClickHouse orders them by LEVEL_ID.

### Level numbers past 2^63

A level number that does not fit a 64-bit integer (`1e20`) is not a level number in SQL; Python
read it as one (pinned by `_Labeler` in `tests/test_ch_levels.py`). Like the funnel step
numbers, Python's underscore spelling (`1_000`) is not read as a number either.

## Pages (`ch/pages/`, phase 5)

Each ported page is asked the same questions as its SQLite function, directly and through its
ClickHouse-only route (`tests/test_ch_pages_wave_a.py`), and answers identically
on the test games except:

### Order of rows that tie (Overview)

The Overview's breakdowns (environment, version, build, country, platform: the 15 groups with the
most players, then the most events) and its busiest events (the 15 with the most events) order
groups that tie on those numbers by value, last first. SQLite left their order to its sorter,
which usually gave that same order but not always.

- Affected: only the order of tied rows, and so which of them is 15th when a tie straddles it.
- Pinned by: `_settled` in `tests/test_ch_pages_wave_a.py` (both answers with ties ordered by
  value must be equal).

### Previous runs that tie (Sessions)

The Sessions page lists launches after a background exit by reason, most first, and ties in the
order their first launch was met; ClickHouse meets them in time order (client time, then event
ID). SQLite met them in the order its query plan read the events: time order without a segment,
but another order (by player) when a segment or chip narrowed the players. The ad formats under
them are ordered the same way.

- Affected: the order of reasons (and formats) with equally many launches, under a segment.
- Pinned by: `_runs_settled` in `tests/test_ch_pages_wave_a.py` (the segment cases compare with
  ties ordered by reason; without a segment the order must be identical).

### Envelope values that were numbers, shown

The parity fixture's old row with `"app_version": 7` (see "Envelope values that were numbers"
above) appears in the Overview's version breakdown as the text `"7"`; SQLite showed the number
`7` (and sorted it before every text value). Pinned by the same test.

### Parameter values sent as numbers, shown as groups (Performance)

Where it breaks groups players by parameters of their latest device snapshot and session start
(`device_model`, `os_version`; tier and RAM band are derived and unaffected). A value sent as a
JSON number (`"os_version": 11`) is shown as the text `"11"`; SQLite showed the number `11`, and
kept it in a group apart from players who sent the text `"11"`.

- Affected: only games whose SDK sends these as numbers; the SDK sends them as text.
- Why: parameters are stored as text (see "Decimal text of numbers"); grouping by the JSON type
  as well would need every snapshot's raw envelope.
- Pinned by: `test_performance_device_groups_match` in `tests/test_ch_pages_wave_a.py`.

### Totals read without FINAL (Games list, live meter)

The Games list totals and the live ingest meter count every event of a game (or every event by
receipt time), on every visit or poll. They read without `FINAL`, so a duplicate that two racing
identical SDK retries slipped past the ingest ID check (PLAN.md §2.2) is counted until the
background merge removes it. The range pages (Overview, Sessions, Performance) read with `FINAL`.
Churn risk counts distinct days and players only, which a duplicate cannot change.

- Affected: only the seconds to minutes between such a race and the next merge; SQLite never
  stored the duplicate.

### Order of rows that tie (Ads)

The Ads lists cut at a limit or ordered by a count (revenue groups, health groups and load errors,
serving groups, load failures, creatives, a failure's ad units, countries, versions, placements
and players) order rows that tie on that count by value: first value first when every row fits
under the limit, last value first when the limit cuts (`_top` in `ch/pages/ads.py`). SQLite left
them to its sorter, which gave either order depending on the query plan.

- Affected: only the order of tied rows, and which of them is last when a tie straddles a limit.
- Pinned by: `_serving_settled` and `_failure_settled` in `tests/test_ch_pages_wave_c.py` (both
  answers with ties ordered by value must be equal); every other Ads list is compared as is.

### Parameter values sent as numbers, shown as groups (Ads, Acquisition, count_events)

As on Performance (above): an ad's FORMAT, PLACEMENT, NETWORK, AD_UNIT, REASON or CREATIVE_ID, and
an install record's MEDIA_SOURCE, CAMPAIGN, CHANNEL, AD, SITE_ID or AF_STATUS, sent as a JSON
number is shown as its text (`"3"`); SQLite showed the number `3`. The SDK sends them as text.
`count_events` parameter grouping likewise returns text keys, including level numbers.

### No size refusal (Retention)

SQLite answered 400 "Too many session starts to analyze" when the filtered session starts of all
time passed `MAX_FUNNEL_EVENTS`, because it replayed them in Python. ClickHouse counts them in SQL
and always answers (within the query limits, which give the usual 503 when hit).

### Which players a very large cohort keeps (Acquisition)

Acquisition reads at most `acquisition.MAX_PLAYERS` (200,000) players whose first open is in the
range. SQLite kept whichever 200,000 its query met first; ClickHouse keeps the earliest first
opens (then by player). No game is near the limit.

### No size refusal (Funnels)

Like Retention: SQLite answered 400 "Too many events in this range for a funnel" past
`MAX_FUNNEL_EVENTS` step events; ClickHouse folds each player's steps in SQL and always answers
within the query limits. Every number is otherwise the same (`test_funnel_matches`).

### No size refusal (Journeys)

The same for Journeys and its player list: SQLite answered 400 "Too many events in this range"
past `MAX_FUNNEL_EVENTS` events in the range, because it walked them all in Python. ClickHouse
walks each player's events in SQL and sends Python only the events between the two steps (at
most `MAX_PLAYER_EVENTS` per player), so it answers. Both refusals are pinned by
`test_no_size_refusal`; every answer is otherwise the same (`test_journeys_match`).

## Pages, wave B (`ch/pages/`, phase 5)

Filter menus, the mappings verdict, Events and one event's detail, Content / catalog, one
player's summary, the Players list, its chip options, saved-group counts and listed players'
values, and Level difficulty are asked the same questions as their SQLite functions, directly and
through their ClickHouse-only routes (`tests/test_ch_pages_wave_b.py`), and
answer identically on the test games except:

### Envelope values that were numbers, shown (filter menus, event detail, Players)

The parity fixture's old row with `"app_version": 7` (see "Envelope values that were numbers"
above) is shown as the text `"7"`: in the version filter menu and the newest published build, in
an event's versions and newest version, and as a player's newest version. SQLite showed the
number `7`, and in the filter menu sorted it before every text value among values with as many
players and events.

- Affected: legacy rows only.
- Pinned by: `_texted` and `_menus_settled` in `tests/test_ch_pages_wave_b.py` (the SQLite answer
  with that number written as text must equal the ClickHouse one; without the legacy row, the
  SDK game's menus must match in order too).

### Order of values that tie (Content / catalog)

Content lists each event's parameters, most sent first, and up to 50 of each parameter's values,
most common first. Among values (and parameters) sent equally often SQLite returned them in its
sorter's order, which follows no rule a reader can see (neither the value nor the order sent);
ClickHouse orders them by value, numbers by size, and parameters by name. When the 50th value
ties with others, which of them make the list can differ.

- Affected: the order of tied values and parameters, and which tied values fill the last places.
- Pinned by: `_catalog_settled` in `tests/test_ch_pages_wave_b.py` (ties ordered by text, the
  values tying with the 50th left out, every count and the order of events must match).

### Formerly answered from SQLite

Wave B left the Players list value columns and money sorts, and the cost, paid-back and
churn-risk chips, on SQLite. Wave D answers them from ClickHouse too (see below).

### Reads without FINAL

The mappings verdict (does any recent event stand for a moment or match a rule) and the event
names it reads read without `FINAL`: a duplicate cannot change whether something matched. Every
count of a range reads with `FINAL`.

## Exports and maintenance (phase 6)

### Native Parquet JSON whitespace

The ZIP keeps the same members, columns, parameter types, event ordering and dictionary/analysis
text. `params_json` in native ClickHouse Parquet uses the raw parameter object's JSON spacing;
SQLite's PyArrow writer re-serialized it with Python's default spaces. The JSON object is the
same. JSONL preserves each stored raw envelope, including fields unknown to the current server;
its whitespace/Unicode escapes can likewise differ from SQLite's serialization. The manifest's
`uncompressed_bytes` measures the bytes actually written, so it may differ for those envelopes.

- Pinned by: `tests/test_ch_exports.py` (compare decoded rows, Parquet types, decoded parameter
  objects, manifests apart from export time/byte length, and byte-identical documentation).
- Events whose client time ClickHouse could not represent keep their original text in JSONL;
  the typed Parquet `client_ts` is the effective client time (receipt time), like every typed
  ClickHouse time read. This follows the event-time rule in PLAN.md §2.1.

### Worker upkeep

Worker control, heartbeat and daily health sampling remain; facts progress and summary backlogs
are empty. `storage_report` and SQLite maintenance flags are removed. Status reads ClickHouse
system tables. Tests cover worker acknowledgements and daily samples directly.

## NutBot and MCP tools (phase 6)

Every NutBot tool, and so every MCP read-only tool (`mcp_server.READ_ONLY_TOOLS`), reads events
through `ch/tool_reads.py`: the same
functions as the pages, with the same answers and the same "this game doesn't send X"
(`available: false`) replies. `tests/test_ch_tools.py` asks both stores the same tool questions
on the test games, checks that no tool opens a SQLite event table, facts table or summary while
reading ClickHouse (and that every read tool is listed there), and runs
`scripts/nutbot_questions.py`'s questions through both stores. Besides the page entries above
(legacy number versions, tie order of catalog values), they answer differently in these ways:

### Bounds come from ClickHouse, not the tool layer

On SQLite the tier-3 tools (`bounded.py`) cut a long range to `AVN_FREEFORM_MAX_DAYS` and run
under the read budget (`AVN_READ_DEADLINE_SECONDS`). On ClickHouse the range is never cut and no
read budget is spent: the query limits of the read user (`AVN_QUERY_SECONDS`, `AVN_QUERY_MEMORY`)
bound every read, and a read they stop answers `available: false` with the reason ("ClickHouse
stopped this read (timeout)") and a hint to narrow the range or add a filter, as the size
refusals do. `find_players` keeps its cap on the money sorts (`MAX_VALUE_SORT_PLAYERS`) on both
stores, because both work out every matching player's value before ranking.

- Pinned by: `test_tool_limits_do_not_clamp_clickhouse`, `test_find_players_values`.

### Behaviour sequences are never sampled (get_behaviour)

SQLite replays each player's events in Python and, past `MAX_SEQUENCE_ROWS` events, uses a stated
random sample of players for the pairs, triples and loops (`sequences_sample`). ClickHouse builds
every player's sequence in SQL, so the answer counts everyone and has no `sequences_sample`. Among
sequences, loops, dominant parameters and weekly movers that tie, ClickHouse lists them by name
(SQLite in the order it met them).

- Affected: tied rows' order; ranges big enough for SQLite to sample.
- Pinned by: `test_tool_analysis` (tied rows sorted before comparing).

### Parameter and state order (get_game_setup)

An event's parameters and states are listed as Content lists them (see "Order of values that
tie"), so their order can differ where SQLite's followed its sorter.

- Pinned by: `test_setup` (each list sorted before comparing).

### Value columns: the text of numbers in a text column (Players, find_players)

A value column (a parameter's latest, first or most common value) with any text in it is text on
every row, as on SQLite. Sorting such a column, ClickHouse writes a whole number as SQLite's
`CAST` does (`7`, or `7.0` when it was sent as a decimal) but other decimals as ClickHouse writes
them (SQLite writes 15 significant digits; `1e+20` and similar can differ too). The values shown
are SQLite's exactly (worded in Python by `rules.metric_value` and `rules.sql_text`). Two events
of one player at the same microsecond break a "latest" or "first" tie by the JSON text the game
sent, as SQLite's keyed text does.

- Affected: only the order of rows in a mixed text-and-decimal column sorted by that column.
- Pinned by: `test_players_value_columns_and_money_sorts_match`, `test_find_players_values`.

## Pages, wave D (`ch/pages/`, phase 5)

One player's profile and raw events (`player.py`), Event setup, its rule preview, Discovery and
dictionary import (`dictionary.py`), the live event stream and the standard-version badge
(`setup.py`), Data health by day and Server status (`health.py`), the Levels table, its features
and player lists (`levels.py`), the Players list's value columns and money sorts
(`players_list.py`), cost, paid-back and churn-risk chips and saved-group counts with them
(`players_chips.py`), Acquisition cohorts of one media source, and deleting a version
(`cleanup.delete`) are asked the same questions as their SQLite functions
(`tests/test_ch_pages_wave_d.py`) and answer identically on the test games except:

### Levels: the same walk, fed from ClickHouse

Not a difference, a note: Levels decides who started, finished, failed, quit or came back by
walking each player's history in order (`journeys.player_levels`). ClickHouse sends that history,
player by player and in (client time, event ID) order, to the same Python walk, so every number,
group and player list is SQLite's, and so are the "Too many events" refusals past
`MAX_FUNNEL_EVENTS`. An all-SQL version ran out of the query memory limit on the test games.

### Live events: paged by receipt time

SQLite paged the live stream by row number, in the order events were stored. ClickHouse pages by
receipt time: the cursor (and each event's `cursor`) is the receipt time in microseconds since the
epoch, events received at the same time (one SDK batch) are shown in event-ID order, and a page
never ends inside one batch, so a full page can hold a few more than `limit` events. A filtered
first look reads the newest `live_tail.SCAN_ROWS` events by receipt time.

- Affected: the order of one batch's events, and the size of a full page. An event whose batch
  was received before the stream's cursor but stored after the stream read past it (two batches
  received within the same moment, committed in the other order) is not shown by an open stream;
  reopening the page shows it. The standard-version badge reads the newest events by receipt time
  then event ID (SQLite: the last stored).
- Pinned by: `test_live_receipt_cursor` (every event exactly once through pages of 1, 7 and 200,
  whatever the ties at their edges; the newest 200 by receipt time and event ID).

### Order of example values that tie (Event setup)

Event setup shows up to six example values per parameter, most common first among the most recent
`MAPPING_SCAN` events. Among values seen equally often SQLite kept its sorter's order; ClickHouse
orders them by event name, parameter, numbers before text, then value. When a sixth place ties,
which value fills it can differ.

- Affected: the order of tied example values and which tied value is last shown. The test games
  have no such tie at a place that shows (`test_mappings_preview` compares whole answers, per
  version and for the verdict).
- A version sent as a number (the parity game's legacy `"app_version": 7`) is found when Event
  setup is asked for version `"7"` (see "Envelope values that were numbers"); SQLite found none.

### Server status from ClickHouse's system tables

The Status page's database list measures the event store through `system.parts`,
`system.merges` and `system.disks` instead of SQLite files: a game's size is its active parts'
bytes on disk (`file_bytes`; `table_sizes` holds `events` and the bytes being `merging`), its
events are the parts' rows (before merges remove a racing duplicate), and the disk is
ClickHouse's. There is no WAL, reusable free space, summary backlog, daily size history, growth
rate, events per day, data days or archive, so those read 0, empty or null, and no WAL or lag
warning is raised.

- Affected: the Status page's database section only; the worker and memory sections are the same.
- Pinned by: `test_health` (Data health by day matches SQLite exactly for both time bases; the
  status answer has SQLite's keys).

### Cost chips list their players in player order

Both paths now list a cost or paid-back chip's players sorted by player ID (SQLite listed them in
the order its acquisition read met them). A list of players is a set to every reader, so no
answer changes.


## Cutover record and status encoding

ClickHouse app-record DateTime64 values use the server's canonical six-digit microsecond text.
A `fetched_at` with zero microseconds may therefore show `.000000` where the former SQLite
answer omitted the fraction. `test_ch_pages_wave_c` and `test_ch_pages_wave_d` settle only this timestamp precision before
comparing; the instant and every other value remain exact. Status no longer returns the two
archive-directory warning fields or a per-game retention setting because there is no archive or
retention service.

Racing ingest retries can each report their submitted batch as accepted before either insert
flushes. Every request still accounts for all its rows and exact `FINAL` reads count one event;
the batch ID check drops retries received after a flush. The ingest tests pin both cases.

### Usage metadata after the cutover

Dashboard reads served by the admin cache report source `cache`. ClickHouse reads no longer
report a facts source or SQLite instruction steps. Those rows use source `unknown` when no
other source was marked, and `rows_read` is null. Historical source values remain readable.
Route, surface, actor, filter-name privacy, elapsed time and outcome accounting stay unchanged;
`tests/test_usage.py` pins the current contract.

Retention fixtures keep their recorded local calendar day when evaluating clock-dependent
metadata. Tests reconstruct an equivalent local noon from `latest_complete_day`, rather than
using the machine's current date; the complete answer and every cohort count still compare.
