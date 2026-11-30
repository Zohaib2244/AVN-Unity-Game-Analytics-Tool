# Unity SDK changes for smaller, faster collection

These are changes for the Unity plugin (its C# source is not in this repository). The server
already supports everything below, so each change can ship in a plugin release on its own, and
older plugins keep working.

The aim is fewer bytes over the network, fewer requests and fewer events that repeat what the
server already knows. The ordering is by value for effort.

## 1. Compress every upload with gzip

**What:** gzip the JSON body of `POST /v1/events` and send `Content-Encoding: gzip`.

**Why:** event JSON compresses about 5 to 10 times (the same keys and values repeat in every
event). A batch that is 60 KB today goes out as about 8 KB, which matters on mobile data and in
the short window at pause/quit.

**Server side:** done. The ingest app inflates `gzip` bodies and caps the inflated size at
`AVN_MAX_BODY_BYTES` (default 1 MiB), so keep a batch's uncompressed JSON under that limit. Any
encoding other than `identity` or `gzip` gets `415`.

```csharp
byte[] json = Encoding.UTF8.GetBytes(body);
byte[] packed;
using (var output = new MemoryStream())
{
    using (var gzip = new GZipStream(output, System.IO.Compression.CompressionLevel.Fastest))
        gzip.Write(json, 0, json.Length);
    packed = output.ToArray();
}
var request = new UnityWebRequest(url, "POST");
request.uploadHandler = new UploadHandlerRaw(packed);
request.downloadHandler = new DownloadHandlerBuffer();
request.SetRequestHeader("Content-Type", "application/json");
request.SetRequestHeader("Content-Encoding", "gzip");
```

`System.IO.Compression` works with IL2CPP on Android and iOS. If a platform build lacks it, fall
back to an uncompressed body for that build.

## 2. Send the shared fields once per batch in `context`

**What:** put the fields that are the same for every event in the batch into the batch's
`context` object, and leave them out of each event:

```json
{
  "context": {
    "user_id": "…", "device_id": "…", "session_id": "…",
    "app_version": "1.4.0", "build": "104", "platform": "android",
    "environment": "production",
    "standard": "avn-events", "standard_version": 3
  },
  "events": [
    {"event_id": "…", "name": "LEVEL_ANALYSIS", "client_ts": "…", "params": {"STATE": "Started"}},
    {"event_id": "…", "name": "AD_ANALYSIS", "client_ts": "…", "params": {"STATE": "Show"}}
  ]
}
```

**Why:** today each event repeats about 250 bytes of identity and build fields. In `context` they
are sent once per batch.

**Rules (enforced by the server):**
- A field set on an event overrides `context` for that event. So a batch that straddles two
  sessions can still put the new `session_id` on the events that need it. Simplest is to start
  a new batch when the session changes.
- Every event must still end up with `session_id`, `app_version`, `build`, `platform` and
  `user_id` or `device_id`. Otherwise the batch is rejected (`422`) and lost. Unit-test this.
- Unknown `context` fields are ignored, so adding one later is safe.

**Server side:** done (`BatchContext` in `models.py`). The server still stores each event
complete, so this saves network bytes and upload time, not database size.

## 3. Send bigger, fewer batches

**What:** flush when 200 events are queued or 30 seconds have passed, whichever comes first.
Keep the immediate flush on pause and quit, and keep sending `X-AVN-Delivery: app|pause|quit|worker`.

**Why:** each request costs a TLS round trip, an API-key check and a database transaction on the
server. With 1 and 2 in place, 200 events are only a few KB on the wire.

**Limits:** at most 500 events per batch and `AVN_MAX_BODY_BYTES` of uncompressed JSON. The
server's per-key rate limit is `AVN_REQUESTS_PER_MINUTE`. On `429`, wait for `Retry-After`. On
`403` (game archived), keep the queue and retry later, as the plugin does now.

## 4. Stop re-sending values that have not changed

These events are the largest per row in a typical game, and most of their content repeats.

| Event | Today | Change |
|---|---|---|
| `REMOTE_CONFIG_ANALYSIS` `Applied` | one event per key, each carrying the **whole** config JSON in `VALUE` | send one event per key with only **that key's** value, and only when the value differs from the last one sent (keep the last-sent values on disk) |
| `PLUGIN_HEALTH_ANALYSIS` `Config` | every launch | only when `PLUGIN_VERSION` (or another field in it) changes, plus once after install |
| `APP_ANALYSIS` `Snapshot` | every launch | keep. Player pages read the latest snapshot. Leave out fields whose value is the default (`0`, empty) if the dashboards treat a missing key as that default; check with the owner first |
| Device details on `session_start` | every session | once per launch is enough; don't repeat them on other events |

Do **not** remove ad lifecycle states (`LoadSent`, `Loaded`, `LoadFailed`, `Show`, `Displayed`,
`Clicked`, `Closed`, `Revenue`, `Blocked`): the Ads, ad-health and stability pages read every one
of them.

## 5. Keep parameter values short and typed

- Send numbers as JSON numbers, not strings (`"LEVEL_NUMBER": 12`, not `"12"`). The server keeps
  the type, and number comparisons and sums only work on numbers.
- Round floats to the precision that means something: `SECONDS` to 0.1 or 0.01, `REVENUE` to 6
  decimal places. `round(x, 4)` instead of 15 digits saves about 10 bytes per value.
- Error texts (`ERROR` on `LoadFailed`) can be long. Cut them to about 200 characters on the
  device. The server refuses any string over 1024 characters, which rejects the whole batch.
- At most 50 parameters per event, names up to 80 characters.

## 6. What not to change

- `event_id` stays a fresh UUID per event. The server uses it to drop duplicates when the SDK
  retries a batch.
- `client_ts` stays the device time with its UTC offset, to the microsecond. Pages order a
  player's events by it.
- `seq` stays on every event. Session state (crash and exit detection) needs it.

## Checking a plugin build

1. Point a development build at a local server (`scripts/dev.sh`) and play a few levels.
2. The Sessions page's quality table should show the new version with no rejected batches.
3. A player's Raw events should show the same fields as before: `context` fields appear on every
   event, because the server merges them in.
4. Compare upload sizes before and after in Android Studio's Network Inspector or with a proxy.
