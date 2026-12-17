# Remote Config

Change a game's values without shipping a build. It is switched on per game by an admin on the
**Experimental** page (or for every game with `AVN_REMOTE_CONFIG=true`).

## On the website

A game with the feature has a **Config** page:

- **Variables**: key, type (`int`, `float`, `bool`, `string`, `json`), default, optional bounds or
  allowed values, and whether it may change during a session (`live`).
  Only a person on this page or an agent with a writing key (`add_variable`) creates a variable. A
  build sends the list of keys its code reads, but that only fills "Read by N builds" and stops a
  test no build could run; it never adds or changes a variable.
- **Overrides**: ordered "for these players use this value" rules by platform, country and app
  version. The first one that matches wins.
- **Publish**: nothing reaches a game until the draft is published. Every version is kept and can
  be restored. Settings changes make a new version with the previous values.
- **Delivery**: how many launches used fresh, cached or built-in values, failed fetches by reason
  and which version players are on.
- **Fetch status beside each variable and player**: the Variables list shows how often each
  variable was fetched in the last 7 days (and by how many players), says "Not fetched" when
  others were but it wasn't, and an open row shows which values were handed out. A player's
  Summary has a "Remote config fetch" card: launches on fresh, cached or default values, failed
  fetches by reason, the version they are on and their latest few launches, all from their own
  `REMOTE_CONFIG_ANALYSIS` reports. A failed fetch carries no variables, so it counts per player
  and per game, never per variable.
- **Settings**: how often games ask again, and a pause switch that sends every player back to the
  values built into the game.

Anyone who can see the game may edit the draft. Publishing, restoring, removing a variable and
settings need a team lead or an admin.

## The public endpoint

The collection service serves `POST /v1/config` beside `POST /v1/events`, with the game's API key
in `X-API-Key`. Your proxy or tunnel must forward it (see `DEPLOYMENT.md`); if something in front
answers with a sign-in page, games keep their built-in values.

Request (unknown fields are ignored):

```json
{
  "user_id": "optional", "device_id": "needed when there is no user_id", "session_id": "…",
  "app_version": "1.4.0", "build": "42", "platform": "android", "environment": "production",
  "installed_at": "2026-12-01T10:00:00Z",
  "device": { "tier": "mid", "ram_mb": 4096 },
  "manifest": { "hash": "…", "keys": [{ "key": "ad_interval", "type": "int", "live": true }] },
  "have": { "config_version": 3, "etag": "…" }
}
```

Answer:

```json
{
  "config_version": 4, "etag": "…",
  "values": { "ad_interval": 60 },
  "live": ["ad_interval"],
  "experiments": [],
  "refresh_seconds": 900
}
```

- `values` is the complete set for this player: a key the game reads that is absent means "use the
  value built into the game", and an empty set clears anything cached.
- A build that lists its keys in `manifest` only gets those keys, and not one whose type differs.
- `304` with no body: the `etag` sent in `have` (or `If-None-Match`) is still current.
- `"off": true`: the feature is off for this game. Same meaning as an empty set.
- `429` with `Retry-After`: more than 30 requests from one player in 10 minutes.
- A version published or a feature switched on reaches this service within about 10 seconds.

## What the SDK reports

`REMOTE_CONFIG_ANALYSIS` events, which the Delivery tab reads:

| `STATE` | Parameters | When |
| --- | --- | --- |
| `Applied` | `CONFIG_VERSION`, `SOURCE` (`fresh`, `cached`, `default`), `FETCH_MS` | the game starts using values |
| `FetchFailed` | `REASON` (`timeout`, `offline`, `http_4xx`, `http_5xx`, `bad_response`) | a fetch failed |
| `Rejected` | `KEY`, `REASON` (`type_mismatch`) | a value didn't fit what the game reads |

A game that has opted out of analytics, or has the SDK disabled, fetches nothing.

## Audiences and A/B tests

The same per-game switch enables Audiences, Tests and the planner. See the
[A/B testing guide](experiments/PLAN.md) and the [Unity SDK contract](experiments/SDK.md).

## Why things exist (for people and agents)

AVN keeps the reason next to each thing, so nobody has to ask the person who made it:

| Thing | Required when it is made | Where an agent reads it |
|---|---|---|
| Variable | What it changes in the game (description); a request also says where it is used and why | `get_config`, `get_story` (kind `variable`) |
| Test | The idea: what you expect and why | `list_experiments`, `get_story` (kind `experiment`) |
| Audience | What it is for | `list_audiences`, `get_story` (kind `audience`) |
| Proposal | Reasoning and evidence | `get_inbox` (`include_decided` keeps approved and rejected ones) |

`get_story` also returns the tests, overrides, proposals and learnings that touch the item and a
timeline of who changed it, when, through what and for what reason. A test that ends without a
decision (stopped by a lead, a safety check or the time limit) writes a learning with its idea and
why it ended, and a rejected proposal for a variable is filed under that variable. Outside agents
start with `get_analysis_guide` topics `remote-config` and `experiments`.

