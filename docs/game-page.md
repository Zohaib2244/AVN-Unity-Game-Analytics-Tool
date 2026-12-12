# Game info API

The Game info page keeps the website route `/games/{id}/history` and has two tabs, Timeline and
About. Both admin GET routes are available to anyone who can see the game. Times are UTC ISO 8601
text. Admin reads can use the shared read cache.

## Timeline

`GET /v1/games/{game_id}/history` keeps its response
`{"entries": [], "more": 0, "small_builds_left_out": 0}` and its existing entry shapes. See
[Game history](history.md) for the entry sources and small-build rule.

Build entries can include `events_added` and `events_stopped`. Each list is sorted by event name,
contains at most 30 names, and is omitted when empty. Comparisons use the order the server first
received events for each visible build, with editor/development data and suppressed small builds
excluded. Release entries without received events do not participate. The comparison uses the
whole sequence before a date filter or response limit is applied.

- `events_added` contains names the build sent that no earlier build sent. The first observed
  build has no additions.
- `events_stopped` contains names sent by at least 5% of the previous build's distinct players,
  and by neither this build nor any subsequent build. It is computed only for builds with at
  least 20 distinct players.

Dictionary edits add one entry per UTC day, actor and action. `at` is the latest time in that
group. `names` contains up to 20 distinct event names sorted by name. `more` is the number of
other names in the group.

```json
{"type":"dictionary","at":"2026-01-15T10:30:00.000000+00:00","actor":"a@b.c","action":"edited","names":["LEVEL_ANALYSIS"],"more":0}
```

| Audit action | Timeline action |
| --- | --- |
| `dictionary.set` | `edited` |
| `dictionary.delete` | `removed` |
| `dictionary.confirm` | `confirmed` |
| `dictionary.mapping` | `mapped` |
| `dictionary.import` | `imported` |
| `dictionary.import_undo` | `import_undone` |

For imports and undo, the audit detail describes a batch, so `names` is `[]` and `more` is 0.
Version comparison's `what_changed` excludes dictionary entries.

## About

`GET /v1/games/{game_id}/about` covers all received data with the same editor/development
exclusions as Timeline. Unknown times and versions are `null`.

```json
{
  "game": {
    "id": "00000000-0000-4000-8000-000000000001",
    "name": "Puzzle",
    "bundle_id": "com.example.puzzle",
    "platform": "android",
    "notes": ""
  },
  "first_event_at": "2026-01-01T10:30:00.000000+00:00",
  "last_event_at": "2026-01-16T10:30:00.000000+00:00",
  "builds": 7,
  "current": {
    "app_version": "1.2.0",
    "build": "12",
    "first_seen": "2026-01-15T10:30:00.000000+00:00",
    "sdk_version": "2.1.0",
    "plugin_version": null
  },
  "config": {
    "on": true,
    "version": 4,
    "published_at": "2026-01-15T10:30:00.000000+00:00",
    "actor": "a@b.c",
    "paused": false,
    "values": [
      {"key":"ad_gap","type":"int","default":60,"overrides":1,"live":false,"description":""}
    ]
  },
  "events": [
    {
      "name": "LEVEL_ANALYSIS",
      "description": "",
      "documented": false,
      "hidden": false,
      "count": 1200,
      "players": 95,
      "first_seen": "2026-01-01T10:30:00.000000+00:00",
      "last_seen": "2026-01-16T10:30:00.000000+00:00",
      "first_version": "1.0.0",
      "last_version": "1.2.0",
      "in_current": true,
      "params": [{"key":"STATE","description":"","values":["Complete","Start"]}]
    }
  ],
  "more_events": 0
}
```

- `current` is the newest build the Timeline shows (first received last, with at least 3 players
  or a release record), so one test run never becomes the current version; `builds` counts the same
  set. A game whose builds are all smaller uses all of them. `current` is `null` with no builds.
  `sdk_version` and `plugin_version` come from the latest game-wide report in `game_sdk`.
- `config` is `{"on":false}` when Remote Config is off. If it is on and has never been
  published, `version`, `published_at` and `actor` are `null`, `paused` is false and `values` is
  empty. Values and override counts come from the published snapshot. Descriptions absent from
  older snapshots are empty strings.
- `events` is the union of received and dictionary event names, sorted by decreasing count then
  by name. At most 200 are returned and `more_events` counts the rest. An event never received
  has zero events and players and null times and versions. Receipt order supplies the first and
  last reported app versions. `documented` means the description is non-blank. `in_current`
  means the current build sent the name.
- `params` contains up to 30 observed or dictionary keys, sorted by name. Each has up to eight
  distinct sample values as strings. A dictionary parameter never received has `values: []`.

## Read-only tools

NutBot and MCP expose `get_history` and `get_about_game`. The About tool uses the same data
and keeps an ordered prefix of up to 20 events, six parameters per shown event and three sample
values per shown parameter. It may shorten long text or leave out additional events and config
values to fit. `more_events` counts all omitted events. `cuts` counts omitted config rows, omitted
parameters in shown events, omitted samples from shown parameters, and shortened text fields.
Parameter and sample cut counts are relative to the API caps.
