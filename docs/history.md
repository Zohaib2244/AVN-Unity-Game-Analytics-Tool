# Game history

One timeline per game of what changed and when, so a change in the numbers can be matched to it.
It is on **Game info → Timeline**, in NutBot and MCP (`get_history`), and `compare_versions` adds
`what_changed` from it. The About tab shows the current build, published Remote Config and the
all-time event catalog. See the [Game info API](game-page.md).

| Entry | Where it comes from |
| --- | --- |
| Build | Every version and build in the game's events, dated by when the server first received it, so builds from before this existed are there too. Editor and development builds are left out. Published builds can show event names they introduced or stopped sending. |
| Release notes and commit subjects | `POST /v1/releases`, sent by the editor plugin after a build (below). |
| Config version | Every published [Remote Config](remote-config.md) version: values before and after, who, and why. |
| Remote Config on or off | The audit log. |
| Dictionary | Audit log changes grouped by UTC day, actor and action. |
| Note | Added by hand on the Timeline tab for things outside the game: ad spend, a store feature, an ad network change, an outage. Anyone who can see the game can add one; its author or a lead can delete it. |

A build seen by fewer than 3 players and with no release record is left out as a test build. The
Timeline response includes the number left out.

## Sending release notes

```
POST {collection address}/v1/releases
X-AVN-Provision-Token: avnp_…
Content-Type: application/json
```

The token is the [connect token](connect.md), not the game's key: the key ships inside the build.
The game must already be connected for that bundle ID and platform.

```json
{
  "platform": "android",
  "bundle_id": "com.panda.puzzle",
  "app_version": "1.3.0",
  "build": "12",
  "notes": "Longer gap between interstitials, and level 9 is easier.",
  "changes": ["feat: interstitial cooldown from remote config", "fix: level 9 blocker count"],
  "commit": "1a2b3c4",
  "branch": "main",
  "built_at": "2026-01-15T10:30:00Z",
  "sdk_version": "1.2.0",
  "plugin_version": "0.5.0"
}
```

| Field | Rule |
| --- | --- |
| `platform` | required, `android` or `ios` |
| `bundle_id` | required |
| `app_version` | required, up to 32 characters; must match what the build reports in its events |
| `build` | optional, up to 32; also as the events report it |
| `notes` | optional; cut at 4000 characters |
| `changes` | optional list, up to 100 lines of 200 characters |
| `commit`, `branch`, `built_at`, `sdk_version`, `plugin_version` | optional |

Unknown fields are ignored. Answers: `200 {"ok": true, "release_id": "…", "updated": false}`,
`400` for a body that doesn't validate, `401` for a missing or wrong token, `404` when no game has
that bundle ID on that platform, `429` with `Retry-After`. Sending the same version and build again
replaces the record.

A release record joins a build on `app_version` and `build` together. If the plugin and the events
disagree on the build number, the page shows the notes and the players as two entries.

A proxy that routes by path must forward `POST /v1/releases` to the collection app without its own
login, like `/v1/provision`.
