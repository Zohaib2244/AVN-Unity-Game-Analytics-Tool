# Connect API (for the Unity editor plugin)

`POST /v1/provision` (also `/v1/connect`) finds or creates the game for an app's bundle ID and returns its collection key,
so a developer never has to ask the owner for one. It is on the **collection** app (the same host as
`POST /v1/events`), not the admin site.

**Each game has exactly one key** (a game is one store: one key for Android, one for iOS), and
this call hands it out:

- **A game that doesn't exist yet:** made at once, pending approval, with its key (events are stored
  while it waits), and a request for the owner.
- **A game that exists** (made by this API, or by an admin by hand; approved or pending): the same
  call returns its key, whoever asks and from whichever machine. No request, no alert.
- **A denied or archived game:** no key.

To ask first and write nothing, send `"dry_run": true` (see [Dry run](#dry-run)).

Contents: [Request](#request) · [Response](#response) · [Statuses](#statuses-and-errors) ·
[Dry run](#dry-run) · [Keys](#how-keys-are-handled) · [Icon](#icon) · [Rate limits](#rate-limits) · [Checking events](#checking-that-events-arrive) · [Versions in batches](#sdk-and-plugin-versions-in-batches)

## Request

```
POST {collection address}/v1/provision
X-AVN-Provision-Token: avnp_…
Content-Type: application/json
```

`/v1/provision` and `/v1/connect` are the same call; plugins use `/v1/provision`. The admin
website uses `GET /v1/connect` for its Requests page, so when one address serves both apps, a
proxy that routes by path can send `/v1/provision` (and `/v1/connect/actions/…`, below, and
[`/v1/releases`](history.md)) to the collection app, beside `/v1/events`, and leave `/v1/connect` to the website. Both need to be
reachable without the proxy's own login, like `/v1/events`: the token and the signed links are
their protection.

The token is the one global connect token an admin makes on the website (**Requests → Connect
token**). It does only this call: it can't read analytics or list games. A missing, wrong, replaced or
revoked token is `401 {"detail": "Invalid provisioning token"}`.

```json
{
  "requested_by": { "name": "Dana Dev", "email": "dana@example.com", "machine": "DANA-PC" },
  "product_name": "Puzzle Panda",
  "product_names": { "ios": "Puzzle Panda HD" },
  "company_name": "Panda Games",
  "android_bundle_id": "com.panda.puzzle",
  "ios_bundle_id": "com.panda.puzzle",
  "app_version": "1.2.0",
  "unity_version": "6000.0.1f1",
  "plugin_version": "0.4.0",
  "sdk_version": "2.1.0",
  "icon": "<PNG, base64>"
}
```

| Field | Rule |
| --- | --- |
| `requested_by.name` | required, 1–120 characters |
| `requested_by.email` | optional, `x@y` form, up to 254 characters |
| `requested_by.machine` | optional, up to 120 characters |
| `product_name` | required, 1–128 characters; the game's name for every store |
| `product_names` | optional `{"android": "…", "ios": "…"}`: a different name for one store |
| `company_name` | optional, up to 128 |
| `android_bundle_id` | optional, `^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$`, 3–255 |
| `ios_bundle_id` | optional, `^[A-Za-z0-9][A-Za-z0-9\-]*(\.[A-Za-z0-9][A-Za-z0-9\-]*)+$`, 3–255 |
| `app_version`, `unity_version`, `plugin_version`, `sdk_version` | optional, up to 64 each |
| `icon` | optional, a PNG as base64 (see [Icon](#icon)) |
| `dry_run` | optional boolean, default `false`: answer what a real call would, and write nothing (see [Dry run](#dry-run)) |

At least one of `android_bundle_id` and `ios_bundle_id` is required. Unknown fields are ignored, so
a newer plugin works against an older server. Text has control characters removed. A request that
doesn't validate is `400 {"detail": "Invalid request", "errors": [{"loc": […], "msg": "…", "type": "…"}]}`.

## Response

`200` with one entry per store that was asked for:

```json
{
  "platforms": {
    "android": {
      "game_id": "3f0c…",
      "name": "Puzzle Panda",
      "bundle_id": "com.panda.puzzle",
      "status": "pending",
      "api_key": "avn_… (4 + 43 characters)",
      "created": true,
      "message": "Waiting for the owner's approval. This key works now: your events are stored while you wait.",
      "request_id": "9a1b…"
    },
    "ios": { "…": "same shape" }
  },
  "ingest_url": "https://collection.example.com/v1/events",
  "api_key_header": "X-API-Key",
  "request_id": "9a1b…",
  "icon": "stored"
}
```

- `status`: `approved`, `pending`, `denied` or `archived`; in a [dry run](#dry-run) also `new`.
- `api_key`: send events with it as `X-API-Key` to `ingest_url`. `null` when there is no usable key
  (`denied`, `archived`, and always in a dry run).
- `created`: `true` when this call made the game.
- `request_id` / `request_kind`: the owner's request for a game this call made (`request_kind` is
  `"game"`); `null` otherwise. The top-level `request_id` is the request this call made, else `null`.
- `dry_run` (top level, only in a dry run): `true`. An older server ignores the field and answers
  as a real call, without it.
- `icon` (only when an icon was sent): `stored`, `kept` (nothing was changed) or `rejected`, with
  `icon_error` saying why. A bad icon never stops the connect.
- Each platform is its own game here, so `android` and `ios` have different `game_id`s and keys.

## Statuses and errors

| Case | Answer |
| --- | --- |
| Game made through connect, or by an admin; approved | `status: "approved"`, its key. No request is made |
| Game made through connect, waiting | `status: "pending"`, its key; no second request |
| Game doesn't exist | created in the configured workspace, `status: "pending"`, its key, a request for the owner (and a phone alert) |
| Game was denied by the owner | `status: "denied"`, `api_key: null`, `message` says why. If **every** asked store is denied or archived the HTTP status is `403` (body as above plus `detail`); if only some are, `200` |
| Game is archived | `status: "archived"`, `api_key: null` (its key would be refused) |
| Wrong or missing token | `401 {"detail": "Invalid provisioning token"}` |
| Too many calls | `429` with `Retry-After` (seconds); see Rate limits |
| Too many requests already waiting | `429 {"detail": "Too many requests are waiting for the owner's decision…"}` (`AVN_CONNECT_MAX_PENDING`, 20 by default). Nothing is made: no game, key or alert. A game that already exists still gets its key; a dry run is never refused for it |
| Too-large body | `413` (the body limit is `AVN_MAX_BODY_BYTES`, 1 MiB by default) |
| Storage down | `503` with `Retry-After`: try again |

**Pending is not blocked.** A pending game's key is accepted by `POST /v1/events` and its events are
stored as normal. When the owner approves, the game becomes a normal game with that history. If they
deny it, the key answers `401 {"detail": "Invalid API key"}` like any bad key, so the SDK keeps its
events; stored events are never deleted.

**How fast a deny reaches collection.** The collection process remembers a key's answer for up to 30
seconds, but a deny, approve, revoked or deleted key made in the admin process bumps a small shared
value that collection reads at most once a second. So a deny stops a key within about a second (and
approving switches it back on as fast), without a registry read for every batch.

## Dry run

`"dry_run": true` asks what a real call would answer and **writes nothing**: no game, key, request,
alert, icon or activity-log row. Each store answers the status it would have: `approved` or
`pending` for a game that is found, `new` for "would be created" (`game_id` is `null`),
`denied` or `archived`. `api_key` is always `null`. The answer carries a top-level `"dry_run": true`,
so a plugin can tell that the server understood it (an older server ignores the field and answers a
real call: if `dry_run` is missing, a real call was made). As for a real call, the HTTP status is `403` when no store
is usable (all denied or archived). The waiting-requests cap is not applied to a dry run, so a real
call that follows can still be refused with `429`.

A plugin calls it first and asks the developer ("No game with iOS ID X yet. Create one?") before the
real call.

## How keys are handled

Each game has **one key**, made with the game and kept. Collection keys keep their full text on the
server (that is how the website's *Copy key* works), so connect hands out **the same key every time**,
from any machine: the game's working key, whatever it is labelled. A call never makes a key it doesn't need; it makes a new key only
for a game that has none working (for example one made before full keys were kept). Should a game
somehow have more than one working key, the newest is the one handed out (every working key still
accepts events). The format is `avn_` and 43 URL-safe characters.

An admin or lead can **Replace key** on the game's API key page (`POST /v1/games/{id}/key/replace`):
a new key is made, the old one is switched off at once (builds that shipped with it stop sending
events, answered `401`), and the change is logged. Connect then returns the new key. There is no way
to add a second key or to delete the key.

## Icon

`icon` is the app icon as a **PNG, base64** (no `data:` prefix). Up to 512 KB once decoded, 16–1024
pixels on each side, a whole file (every chunk's CRC checked, nothing after the end). The server
doesn't re-encode or resize it; send it square at 256–512 pixels. It is stored only for games made
through connect (the ones this call creates, and games it made earlier that have none yet), and
shown on the owner's Requests page. It never overwrites an icon that exists, and **it is never
applied to a game an admin made**.

## Rate limits

- **Wrong tokens**, per address (`AVN_CONNECT_IP_RATE_PER_MINUTE`, 20 a minute by default). Only
  wrong or missing tokens count, so a stranger without the token cannot lock the plugin (or the
  owner's phone buttons) out. The address is the visitor's: `CF-Connecting-IP` when the connection
  comes from our own proxy, else the proxy's `X-Forwarded-For`, else the connection itself.
- **Right token**, per token (`AVN_CONNECT_RATE_PER_MINUTE`, 30 a minute).
- **Wrong Approve/Deny links**, per address, 10 a minute (right links never count).

The token is checked before the body is read, so a caller without it costs one lookup and gets
`401` whatever it sent.

## Checking that events arrive

After Connect, the plugin can show the developer whether the game is really sending data. It calls the
collection app with the game's key, on the same path as the batches:

```
GET {collection address}/v1/events
X-API-Key: <the game's key>
```

```json
{
  "last_event_at": "2026-12-11T05:38:32.161173+00:00",
  "last_event_name": "level_complete",
  "last_platform": "android",
  "last_app_version": "1.2.0",
  "events_last_hour": 42
}
```

- The key check is the one `POST /v1/events` makes: a missing, wrong, revoked, denied or archived key
  is the same `401`; a pending game's key works. Nothing else is returned (no game list, no players),
  and the admin app has no such route.
- The `last_*` fields describe the game's newest event **by receipt time** (one of them when a batch
  arrived together). `events_last_hour` counts events received in the last 60 minutes. Every
  environment counts, editor and development builds included. A game with no event in the last 7 days
  answers `null` fields and `0`.
- The read is bounded: events received in the last 7 days whose own (client) time is also within 14
  days of now, so an event from a device with a very wrong clock is not seen. The answer is kept for 5
  seconds per game.
- One call per second per key; more get `429` with `Retry-After`. These calls do not use the key's
  `AVN_REQUESTS_PER_MINUTE` budget for batches.
- A proxy that routes `/v1/events` to the collection app by path needs no change: it already sends this
  method there.

## Bundle IDs

An ID is found **without regard to case** on both stores (`Com.Panda.Puzzle` finds
`com.panda.puzzle`) and stored as it was first sent. A game made by hand in the website can't use
an ID that is still a waiting or denied request: the `409` names the request, and it is settled on
the Requests page.

## SDK and plugin versions in batches

`POST /v1/events` accepts optional `sdk_version` and `plugin_version` (strings, up to 64 characters)
in the batch's `context`. The server keeps the latest of each per game (one write per game per
minute at most; never on the events) and shows them on the game's settings page. A value that isn't
a short string is dropped, never a `400`.

## The owner's side

Admins see requests on the **Requests** page (waiting ones first, history kept), and can
**Approve**, **Edit** (name, bundle IDs, workspace, icon) or **Deny**. Key requests of earlier
versions (a plugin asking for a key to an admin-made game) no longer exist: at startup the ones
still waiting are closed (status `closed`, reason "Each game has one key now; Connect hands it
out", no alert) and they are not listed. With `AVN_CONNECT_NTFY_URL` set, each
new request also pushes to ntfy with **Open**, **Approve** and **Deny** buttons; the last two POST
to signed, single-request, single-action links on the collection address that work for
`AVN_CONNECT_ACTION_DAYS` (7) days:
`POST {collection address}/v1/connect/actions/{request_id}/{approve|deny}/{expires}/{signature}`
→ `200 {"result": "done"|"already_done", "status": "approved"|"denied", "request_id": "…"}`,
`403` (not a valid link), `410` (expired), `404` (no such request), `409` (already decided the other
way, or changed by someone else a moment ago: look again). They take no body and no login; they are
not part of the plugin's API.

**Deleting a workspace** takes its waiting and denied games with it, as it does the others: they
move with the games when a destination is chosen (still waiting, their keys still working), or are
deleted with them, keys included (the request is then closed as denied, "workspace deleted"). A
workspace that lists no games but holds waiting ones moves them to the first other workspace.

**The links are bearer links.** Whoever holds one can approve or deny that one request until it
expires (`AVN_CONNECT_ACTION_DAYS`, 7 days), and the topic's readers hold them. So the ntfy topic
must be private: use a hard-to-guess topic on your own server, or one that needs a login (set
`AVN_CONNECT_NTFY_TOKEN_FILE` for publishing and subscribe with the same access), and do not share
the topic. A link can't do anything else: one request, one action, and tapping again changes
nothing. **Rotate the secret** on the Requests page (Connect token → *Replace link secret*,
admins only, logged) to end every link sent so far at once, for example when a phone is lost or the
topic leaked; later requests get links signed with the new secret.

**Two deciders at once.** A tap on the phone and a click in the website are handled by different
processes. A decision re-reads the request just before and just after it records itself; if it
changed in between the later decider gets `409` and changes nothing else. A decision is recorded
before the games are switched, and put back if switching fails. (Two writes landing within the same
few milliseconds can still both go through; the later one wins and the games follow it.)
