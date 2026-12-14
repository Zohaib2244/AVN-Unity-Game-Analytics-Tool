# Unity SDK contract for Remote Config and A/B tests

Unity SDK 1.2.0 supports experiment assignments. An admin enables the game's Remote Config
feature to serve them. See [Remote Config](../remote-config.md) for the base endpoint contract.

## 1. Register defaults before init

```csharp
AVNConfig.Register("ad_interval", 90, live: true, min: 30, max: 180);
AVNConfig.Register("starter_price", "4.99");
AVNConfig.Register("tutorial_on", true);
AVNConfig.Register("shop_layout", "{\"rows\":2}", type: AVNConfigType.Json);
AVNAnalytics.Init(...);
```

Types: `int`, `float`, `bool`, `string`, `json`. The list (key, type, default, live) is the
build's **manifest**. Send its SHA-256 as `manifest.hash`, plus the full `keys` list the first
time a build runs. The collection service records the manifest on the first request with those keys.

## 2. Fetch at launch, never blocking startup

`POST {ingest url}/v1/config`, header `X-API-Key` (the game's ingest key), JSON body:

```json
{
  "user_id": "…", "device_id": "…", "session_id": "…",
  "app_version": "1.4.0", "build": "41", "platform": "android",
  "installed_at": "2026-11-30T10:00:00Z",
  "device": {"tier": "low", "ram_mb": 3072},
  "manifest": {"hash": "ab12…", "keys": [{"key": "ad_interval", "type": "int", "default": 90, "live": true}]},
  "have": {"config_version": 17, "etag": "…"}
}
```

- Send the same `user_id` / `device_id` as your events: the server matches players by
  `user_id`, else `device_id`.
- `installed_at` is the first launch time you stored. `device.tier` is `low`, `mid` or `high`,
  the same tiering `DEVICE_ANALYSIS` uses.
- Timeout: 2 seconds. Start the request at launch, but never await it before the first frame.

Answer `200`:

```json
{
  "config_version": 18, "etag": "…",
  "values": {"ad_interval": 60},
  "live": ["ad_interval"],
  "experiments": [{"id": "e1a2b3c4d5", "variant": "B", "keys": ["ad_interval"]}],
  "refresh_seconds": 900
}
```

- `304` (no body): what you have is current (you sent its `etag` in `have` or `If-None-Match`).
- `200` with `"off": true`: Remote Config is off for this game. Drop cached values and use defaults.
- `429`: too many requests for this player. Back off for `Retry-After` seconds.
- `401` / `403`: bad key or archived game. Use defaults.

`values` holds only keys this build knows. A key that's missing means "use your default".

## 3. Cache

Store the last good answer (values, `config_version`, `etag`, `experiments`) atomically: write a
temp file, then rename. At startup load it **before** the fetch returns.

Which values the game uses:
1. the fresh answer (`SOURCE fresh`)
2. else the cache (`SOURCE cached`)
3. else the build's defaults (`SOURCE default`)

## 4. Read values

`AVNConfig.GetInt / GetFloat / GetBool / GetString / GetJson(key)`.

- **Check every value against its registered type and bounds.** If it's wrong, keep the
  default and send `Rejected` with `REASON type_mismatch` and `KEY`.
- **The first read of a key in a session** that belongs to a running test (its key is in that
  experiment's variant) sends `Exposed` once.

## 5. Live refresh

On app foreground and every `refresh_seconds`, POST again with `have.etag`. Back off on errors:
1 min, 2 min, 4 min… up to 30 min.

When the answer changes, apply only the keys in `live`, and raise
`AVNConfig.OnUpdated(changedKeys)`. Launch-only keys wait for the next launch.

## 6. Events (`REMOTE_CONFIG_ANALYSIS`)

Keep sending the `RC_` values as today, and add:

| STATE | When | Params |
|---|---|---|
| `Applied` | once per launch, and after a live update | `CONFIG_VERSION`, `SOURCE` (`fresh` / `cached` / `default`), `EXPERIMENTS` (`e1a2b3c4d5:B,e9f8e7d6c5:A`, empty when none), `FETCH_MS` |
| `Exposed` | first read in a session of a key that a running test changes | `KEY`, `EXPERIMENT`, `VARIANT` |
| `FetchFailed` | config fetch failed | `REASON` (`timeout`, `offline`, `http_4xx`, `http_5xx`, `bad_response`) |
| `Rejected` | a value did not fit the registered type or bounds | `KEY`, `REASON` (`type_mismatch`) |

Send `Applied` for cached values as well. The experiment pass can also record enrolment from
`Exposed` when that is the first report it sees for a player. The first recorded variant is sticky.

The Config → Delivery report combines these SDK reports with server-side request counters. The
server counts each successful response per variable and value source, including hashed unique
players; `Applied` supplies launch source and fetch latency, while `FetchFailed` supplies client
failure reasons. Server counters are best effort, flushed about every 30 seconds, and retained for
90 days. No raw player ID is stored in the delivery stats table.

## 7. While moving off Firebase Remote Config

Read everything through `AVNConfig`. For keys AVN doesn't manage yet, `AVNConfig` may fall back
to the Firebase value. Move a key to AVN by registering it here and creating it on the Config
page with the same default.
