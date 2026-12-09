# Connect API (for the Unity editor plugin)

`POST /v1/connect` finds or creates the game for an app's bundle ID and returns its collection key,
so a developer never has to ask the owner for one. It is on the **collection** app (the same host as
`POST /v1/events`), not the admin site.

Contents: [Request](#request) · [Response](#response) · [Statuses](#statuses-and-errors) ·
[Keys](#how-keys-are-handled) · [Icon](#icon) · [Rate limits](#rate-limits) · [Versions in batches](#sdk-and-plugin-versions-in-batches)

## Request

```
POST {collection address}/v1/connect
X-AVN-Provision-Token: avnp_…
Content-Type: application/json
```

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

- `status`: `approved`, `pending` or `denied` (also `archived`, see below).
- `api_key`: send events with it as `X-API-Key` to `ingest_url`. `null` when there is no usable key.
- `created`: `true` when this call made the game. `request_id` is set on those entries (and top level
  when anything was made) and is `null` otherwise.
- `icon` (only when an icon was sent): `stored`, `kept` (the game already has one) or `rejected`,
  with `icon_error` saying why. A bad icon never stops the connect.
- Each platform is its own game here, so `android` and `ios` have different `game_id`s and keys.

## Statuses and errors

| Case | Answer |
| --- | --- |
| Game exists and is approved | `status: "approved"`, a key. No request is made |
| Game exists and is waiting | `status: "pending"`, a key; no second request |
| Game doesn't exist | created in the configured workspace, `status: "pending"`, a key, a request for the owner (and a phone alert) |
| Game was denied by the owner | `status: "denied"`, `api_key: null`, `message` says why. If **every** asked store is denied or archived the HTTP status is `403` (body as above plus `detail`); if only some are, `200` |
| Game is archived | `status: "archived"`, `api_key: null` (its keys would be refused) |
| Wrong or missing token | `401 {"detail": "Invalid provisioning token"}` |
| Too many calls | `429` with `Retry-After` (seconds) |
| Too-large body | `413` (the body limit is `AVN_MAX_BODY_BYTES`, 1 MiB by default) |
| Storage down | `503` with `Retry-After`: try again |

**Pending is not blocked.** A pending game's key is accepted by `POST /v1/events` and its events are
stored as normal. When the owner approves, the game becomes a normal game with that history. If they
deny it, the key answers `401 {"detail": "Invalid API key"}` like any bad key, so the SDK keeps its
events; stored events are never deleted.

## How keys are handled

Collection keys keep their full text on the server (that is how the website's *Copy key* works), so
connect hands out **the same key every time**: the first call for a game makes a key labelled
`connect` (a game made by the call gets it as its first key); later calls, from any machine, return it. A
call never makes a key it doesn't need. A key switched off by the owner is replaced by a fresh
`connect` key on the next call, unless the game is denied. The format is unchanged: `avn_` and 43
URL-safe characters.

## Icon

`icon` is the app icon as a **PNG, base64** (no `data:` prefix). Up to 512 KB once decoded, 16–1024
pixels on each side, a whole file (every chunk's CRC checked, nothing after the end). The server
doesn't re-encode or resize it; send it square at 256–512 pixels. It is stored for the games this
call creates (and for existing games that have none yet), and shown on the owner's Requests page.
It never overwrites an icon that exists.

## Rate limits

Per address, every call counts, with a right or wrong token (`AVN_CONNECT_IP_RATE_PER_MINUTE`, 20
by default); per token, `AVN_CONNECT_RATE_PER_MINUTE` (30). Over either is `429`.

## SDK and plugin versions in batches

`POST /v1/events` accepts optional `sdk_version` and `plugin_version` (strings, up to 64 characters)
in the batch's `context`. The server keeps the latest of each per game (one write per game per
minute at most; never on the events) and shows them on the game's settings page. A value that isn't
a short string is dropped, never a `400`.

## The owner's side

Admins see requests on the **Requests** page (waiting ones first, history kept), and can **Approve**,
**Edit** (name, bundle IDs, workspace, icon) or **Deny**. With `AVN_CONNECT_NTFY_URL` set, each
new request also pushes to ntfy with **Open**, **Approve** and **Deny** buttons; the last two POST
to signed, single-request, single-action links on the collection address that work for
`AVN_CONNECT_ACTION_DAYS` (7) days:
`POST {collection address}/v1/connect/actions/{request_id}/{approve|deny}/{expires}/{signature}`
→ `200 {"result": "done"|"already_done", "status": "approved"|"denied", "request_id": "…"}`,
`403` (not a valid link), `410` (expired), `404` (no such request), `409` (already decided the other
way). They take no body and no login; they are not part of the plugin's API.
