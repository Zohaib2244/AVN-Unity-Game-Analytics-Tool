# Usage analytics

Owners and admins can open **Usage** from the account menu or read
`GET /v1/usage?days=30` with their existing admin credentials. The range is in UTC calendar
days including today. Activity counts include dashboard/API reads, exports, external MCP
requests, and NutBot tool calls. The report shows the most active accounts or keys, games,
surfaces and tasks, and ranks speed, failures and reads served from facts or raw events per game.

Reads the website repeats by itself (polling the live state, database health and totals, and
the Live events page after its first answer) carry the `X-AVN-Background: 1` header, set by
the web query layer (`readFn` in `web/src/api/queries.ts`) when a polled read already has an
answer and the person did not just press Refresh or save. They are stored under the surface
`background` and left out of the totals, the game, surface and task counts and the accounts;
the report gives their number as `totals.background`, and Speed and Failures still list them
as "Automatic refresh". Every recorded route has a display name in
`web/src/pages/usage/model.ts` (`routeNames`); `tests/test_usage.py` fails when one is missing.

The registry stores the account or key name, game, declared route or registered tool, elapsed
time, outcome, source and an allowlisted request shape. The shape records the date range length,
filter names, segment presence and search kind. `rows_read` is the SQLite virtual-machine steps
a budgeted read took (insights pages and external MCP), counted by the read budget's progress
handler in steps of 100 000, so it is approximate and empty for exports and NutBot tool calls;
daily groups keep its sum. Player IDs, filter values, search terms, and
question text are excluded. Requests with an unknown MCP tool use the declared endpoint
template. Read sources confirmed by the executing helper take precedence over inferred ones.

The admin process flushes the buffer every five seconds and on graceful shutdown. Logging
is best-effort, with bounded memory and writes confined to the registry. A batch lost to a
process exit, overflow or database write failure can leave gaps. Expired details are removed
in batches and replaced by daily groups of game, surface, task, source and outcome.
`AVN_USAGE_DAYS` defaults to 45. Accounts and request shape are absent from archived groups.

The speed table shows the request-level p95 for detailed rows and, when present, the highest
archived group p95. An archived daily group retains its own percentile, so a multi-day
percentile across archived requests cannot be reconstructed.
