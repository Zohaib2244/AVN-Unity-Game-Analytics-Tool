# Where the ClickHouse read layer answers differently, and why

Status: **phase 4 deliverable** (PLAN.md §3, phase 4). The shared read layer
(`avn_analytics/ch/filters.py`, `sessions.py`, `players.py`, `levels.py`) is checked against
today's SQLite code by the parity tests `tests/test_ch_*.py`, which ask both the same questions
over the same events (the synthetic games of `tests/parity.py` and `tests/player_data.py`, copied
into ClickHouse by `tests/ch_load.py`). Everything not listed here gives identical answers there.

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

## Pages, wave B (`ch/pages/`, phase 5)

Filter menus, the mappings verdict, Events and one event's detail, Content / catalog, one
player's summary, the Players list, its chip options, saved-group counts and listed players'
values, and Level difficulty are asked the same questions as their SQLite functions, directly and
through their routes with `AVN_READS` set either way (`tests/test_ch_pages_wave_b.py`), and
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

### Still answered from SQLite

- Players list value columns (a parameter's latest, first or most common value) and the money
  sorts (campaign, earned, paid back) work out each player's value in Python over every listed
  player; the route keeps asking SQLite for those (`players_list.supports`).
- Cost, paid-back and churn-risk chips name players found by the cost service join and Churn risk:
  `player_chips.resolve_costs` still finds them as today before ClickHouse counts or filters.

### Reads without FINAL

The mappings verdict (does any recent event stand for a moment or match a rule) and the event
names it reads read without `FINAL`: a duplicate cannot change whether something matched. Every
count of a range reads with `FINAL`.
