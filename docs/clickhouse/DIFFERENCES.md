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
