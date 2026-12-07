# AVN Analytics

A **self-hosted event analytics pipeline for Unity games**. Collect your game's events into your own database, then export them for whatever you want to do with them:

- **AI agent analysis**: hand a day, week or month of events (plus a data dictionary) to an AI agent such as Claude or Codex and ask it what to change in your game.
- **Built-in dashboards**: daily active users, funnels, player journeys, level-by-level progress and individual player stories, computed live on your own server, plus **NutBot**, an assistant that reads them for you.
- **Custom dashboards**: load the same exports into DuckDB, pandas, Grafana, Metabase or your own tooling.

You own the data, there is no per-event cost, and there is no vendor lock-in. The built-in dashboards cover the everyday questions; for anything deeper, export the raw events and use whatever tool you like.

## Features

- **Drop-in Unity SDK** shaped like Firebase's `LogEvent(name, params)`, so migrating is a find-and-replace.
- **Reliable by design**: events are written to disk first, sent in batches, retried with backoff, and deduplicated by the server. Offline play, app kills and server downtime lose nothing.
- **One isolated SQLite database per game**, with API keys you can issue and delete at any time.
- **Agent-friendly exports** for any range of up to 366 days: Parquet and gzipped JSONL, a data dictionary (`events.md`), an AI guide (`ANALYSIS.md`) and a manifest, in one ZIP. Exports can be filtered like the dashboards.
- **Private management website**, organized game-first: pick a game (Android and iOS versions together), then see its overview (with DAU), funnels, levels, players, exports, events, mappings, keys and settings. See [Dashboards](#dashboards).
- **Rich context on every event**: device, user, session, app version, build, platform, environment, client and server time, ordering sequence and country.
- **Small footprint**: FastAPI plus SQLite, runs happily on a home server or Raspberry Pi class machine.

## How it works

```
Unity game (AVN SDK)
   |  batched HTTPS POST, API key in header
   v
Reverse proxy / tunnel (e.g. Cloudflare Tunnel)   <- only POST /v1/events is public
   v
Ingest API  ->  one SQLite database per game
                      |
Admin API + website (private)  ->  export ZIP: events.jsonl.gz + events.md + manifest.json
```

Two separate applications share the same data directory:

| Service | Purpose | Exposure |
| --- | --- | --- |
| Ingest (`:8100`) | Receives event batches, validates and stores them | Public, through a proxy or tunnel |
| Admin (`:8101`) | Management website and admin API, exports | Private (localhost, SSH forward or your own proxy) |

## Quick start

Requires Docker with Compose.

```bash
cp .env.example .env
mkdir -p data && chmod 700 data
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'   # put this in AVN_ADMIN_TOKEN
id -u; id -g                                                    # put these in AVN_UID / AVN_GID
chmod 600 .env
docker compose up -d --build
curl --fail http://127.0.0.1:8100/healthz
```

Open `http://127.0.0.1:8101`, register a game and copy its API key. The admin site has **no login of its own**: with the defaults every request that reaches it is an admin, so keep the port private. For a remote machine, use an SSH forward (`ssh -N -L 8101:127.0.0.1:8101 user@host`) rather than publishing the admin port, or put [Cloudflare Access](#team-access-and-workspaces) in front of it.

## Unity SDK

The SDK ships as a Unity package (Unity 2020.1+, no dependencies). Import `AVNAnalytics.unitypackage` into your project, fill in the endpoint and key on `Resources/AVNGameAnalyticsConfig.asset`, then:

```csharp
using AVNAnalytics;

AVNGameAnalytics.Initialize();

AVNGameAnalytics.LogEvent("level_complete",
    new AVNGameAnalyticsParameter("level", 3),
    new AVNGameAnalyticsParameter("duration_seconds", 42.5));
```

The SDK source and its README (persistence design, configuration) live inside the package, under `Assets/AVNAnalytics/`; this repository does not keep a copy.

The built package, `AVNAnalytics.unitypackage`, is kept in [`avn_analytics/sdk/`](avn_analytics/sdk/) and
shipped with the app. Everyone who can open the website downloads it under **Settings → Unity SDK**
or **Event setup → Add AVN Events**, or over the API with `GET /v1/sdk/download`. To release a new
build, replace that file in the repository.

### Events collected automatically

| Event | When | Notable params |
| --- | --- | --- |
| `first_open` | Once per install | |
| `session_start` | Launch, or return after 30+ minutes away | `session_number`, language, timezone offset, device model, OS version, device type, screen size |
| `session_end` | Every trip to the background (`end_reason` `background`), a normal quit (`quit`), or the next launch if the app died on screen (`recovered`). One session can have several, so never count them as sessions. Older app versions wrote it only when the next session started | `duration_seconds` (foreground time so far), `session_number`, `end_reason` |

Every event also carries `seq`, a per-session counter for exact ordering.

## Event format

Every stored event has the same envelope, which makes funnels, retention, session and progression analysis straightforward:

| Field | Meaning |
| --- | --- |
| `event_id` | Client-generated UUID, used for deduplication |
| `name`, `params` | Event name and up to 50 string/number parameters |
| `user_id`, `device_id` | Optional player ID and a random per-install ID (at least one required) |
| `session_id` | Random per-session ID |
| `app_version`, `build`, `platform` | Build context |
| `environment` | Optional: `production`, `development`, `editor`… Lets the dashboards hide test data (see [Environments and filters](#environments-and-filters)) |
| `client_ts` | Device time, normalized to UTC and corrected for measured clock skew by the SDK |
| `server_ts` | Server receipt time |
| `country` | ISO country code derived by the server from the request IP; coarse, never GPS, and clients cannot set it |

The SDK needs no location permission on Android or iOS. Because country is derived from the IP address, check your store privacy disclosures.

## Team access and workspaces

For a team, put the admin site behind [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/access/) and set the `AVN_ACCESS_*` variables (see [`DEPLOYMENT.md`](DEPLOYMENT.md#team-access)). Two lists work together, and both must include a person:

1. **Cloudflare** decides who can reach the site at all (add their email to the Access policy).
2. **The Team page** decides what they can do. Anyone who signs in through Cloudflare but isn't listed (or has no workspace) sees a "no access" page that names the admin to contact.

**Workspaces** keep sets of games and people apart, for example work and personal projects. Every game belongs to exactly one workspace, and roles belong to a workspace, so one person can be a lead in one and a member in another. There is always at least one workspace; the first start creates "Default" and puts every existing game and person in it (rename it on the Workspaces page).

| | Admin (every workspace) | Team lead (their workspace) | Member (their workspace) |
| --- | --- | --- | --- |
| View dashboards, funnels, players, exports | ✓ | ✓ | ✓ (assigned games only) |
| Edit funnels and the event dictionary | ✓ | ✓ | ✓ |
| See and copy API keys | ✓ | ✓ | ✓ |
| Register, edit, archive, delete games; icons; create and delete keys | ✓ | ✓ | ✗ |
| Choose which members see a game | ✓ | ✓ | ✗ |
| Create, rename, delete workspaces; move games between them | ✓ | ✗ | ✗ |
| Add people, set roles, read the activity log | ✓ | ✗ | ✗ |

- A workspace is invisible to people who aren't in it: its games, keys and data behave as if they didn't exist, even by direct link. Admins see everything and switch workspace from the sidebar.
- **Moving a game** (Game settings, admin only) moves its other platform version too, with its events, keys, funnels and dictionary. Collection keeps working because keys don't change. Members' per-game access is cleared, and a move is refused if the destination already has a game with the same name and platform.
- **Deleting a workspace** (admin only, type its name to confirm) either moves all its games to another workspace or deletes them (their files go to `data/deleted`, not erased). The last workspace can't be deleted.
- Removing someone from a workspace keeps their other workspaces; removing them from the team blocks them at once.
- `AVN_ADMIN_EMAIL` is always an admin and can't be removed. Requests from your own network (no Cloudflare) count as an admin; turn that off with `AVN_LAN_ADMIN=false`. A request that came through Cloudflare never gets that pass: it must carry a valid Access token, which the server verifies against Cloudflare's published keys (signature, expiry, audience and issuer). The admin token still works for scripts.
- The activity log records changes to games, keys, workspaces, people, access, the dictionary and exports.
- With the `AVN_ACCESS_*` variables empty, everything behaves as before: every request is an admin.

## Dashboards

The website is organized around games. The home page lists your games; Android and iOS versions that share a **name** appear as one game with a platform switch. Open a game to get its own menu:

| Page | What it shows |
| --- | --- |
| **Overview** | Players, new players, sessions and events; daily active users (DAU on the last day, average and peak DAU, WAU, MAU, stickiness); activity per day (players per day is the DAU); a tabbed breakdown by environment, app version, build, country and platform (click a row to filter by it); top events. |
| **Funnels** | Steps you define, in order (up to 100): how many players reach each one, who stops where, and how long it takes. Below it, **Journeys** shows what players did between two steps in plain words, grouped into the most common journeys, plus where players stop. |
| **Levels** | The main metric follows the same players from this level’s start to the next numbered level’s start. Only levels someone started are rows. **Everyone / New players · first session** switches between everyone active in the dates and new players counted within their first session (a drop is then a first session that ended on the level). Click a level to open its own page (`?level=N`) to see who **quit during the level**, who **quit after finishing** it, who **came back later** and who **reached the next level** in the same session, with **how it ended** (pick one to list only those players). A tag is read from the end of the session backwards, past what the game sends by itself, so an ad still open behind a level start is the reason, and an ad's Show and Closed are matched by `AD_ID`. **Left …** means the end of the session reached the server: the player returned, or the app reported leaving. **Last seen …** means it didn't, so it is the last thing heard, not a reason, and the page says how many players that covers. **Came back later** lists players who left the session they started the level in and returned in a later one: why they left, how long they were away, and whether they then passed the level. By default, a player who quit and returned stays in the quit tab too; players who later reach the next level are excluded from Drop in Everyone scope. **Exclude players who came back** is off by default. Turn it on to count only players with no observed later session between their first matching activity in the date range and the selected end date. In New players mode this means new players seen only in their first session. Started, Finished, Drop, percentages and player lists all use this group. This option works in both scopes, follows version updates, and applies to level details, CSVs, occurrence/drop analysis and release comparisons. It is remembered per game in this browser and in saved level views. On new app versions the launch after a session also says how the app stopped (swiped away or closed by Android). Hovering or clicking a tag opens the last event the game logged in that session (session start and end aside), how long after the event before it and after their last event on the level, and what they did right after the level. The player list shows the length of the whole session they were last on the level in (the reported session-end duration, or the first-to-last observed event span) and whether they opened the game again in any later session. Net gains/losses compare starter totals separately and have distinct arrows and labels. Players open in a centred viewer at every screen size. The viewer keeps the Levels filters, sorting and level, and starts at their last event on the level. Levels are quick to come back to: the server keeps one scan of the events per game, days, filters and scope for a minute (the level table and every level’s players share it, so only the first load is slow), and the browser shows what you saw a few minutes ago at once while it updates, returning to the same page of levels. Resting the pointer on the Levels link starts that first load early. A first load that takes more than a couple of seconds says what is happening, counts the seconds and mentions how long it took last time (never a percentage). |
| **Players** | Everyone active in the chosen days, searchable and sortable (last active, first seen, events, sessions, average session length, total playtime, app version). **Add column** (beside *Columns*) adds your own columns from events in three steps: pick the event, optionally narrow it by parameters (`SCREEN` = `rate_us`), then choose what to show: times they did it, highest/lowest/total of a parameter, first/last time, or **its value** (the latest, first or most common value of another parameter, such as the `ITEM` they picked on the rating screen). Each column is a chip you can edit, rename or remove, and sorts like the others (numbers as numbers, text as text, players without a value last). **Players who + Add** keeps only players who did, or never did, an event. Total playtime sums session durations in the selected days and filters. Countries show their full name on hover. Average session length uses finished sessions only. Open a player to see them as a page of their own (**← Players** goes back to the list, **Previous / Next** walk it; from a level the same player opens in a centred viewer instead) with their **raw events** (the default view), grouped by session: hide noise parameters (click a name to hide it everywhere, or pick them in *Choose parameters*), group repeated events, collapse `session_start` into one line, and use **Highlights** (ready-made ones to switch on, grouped as *Levels* (started, completed, failed), *Ads* (interstitial, rewarded, app open) and *Other* (screens, economy, tutorial), shown only when the player has them, each narrowed with **Values** to the states, formats, placements or other parameter values you pick, or your own rules) to see how many events match, in how many sessions, and where they fall in the timeline; `J` / `K` step through matches. With two or more sessions, a **session list** beside the timeline shows one session at a time (date, length and levels played on each), or all of them. **Event Analysis** lists the events on the left and reads the picked one on the right (parameters, their values and the calls), so nothing opens below the list. A **Player info** tab (latest version, build, platform, device and country, and an optional device specification lookup) are one click away. |
| **Sessions** | How long sessions are and how they end. One session is worked out from all its events when the page is read and counts once, on the day it started. Length is the highest `duration_seconds` when the session ended last, otherwise first to last event minus time away; average and median use finished sessions only. A session closes on a quit or recovered end, or once it has been idle (by the server's clock) for its timeout plus 15 minutes: a background end then stands, and a session with no end, or events after its last end, shows as closed by the server. Below that: why players left the app, background trips per session, time away, **why the previous run ended** (Android 11 and up: swiped away or closed by Android, split by the ad that was open) and **data quality** by platform and version (who closed the session, how late ends arrive, duplicates, rejected batches, and the `X-AVN-Delivery` path each batch came by). The first version measured the new way is marked on the trend, and days that can still gain late events are faded. |
| **Exports** | Download the raw events, using the same days and filters. |
| **Event dictionary** | Every event your game has sent or defined, with counts, players, trends, descriptions, parameter types and values, activity by version/environment/country, and raw examples. Describe events in place, set story labels or hidden state, and open an event directly in Mappings. Flags identify missing descriptions, changing parameter types, quiet events and similar names. Dictionary progress is folded below the totals. |
| **Event setup → Mappings** | Shared meanings for Retention, Levels, player stories and journeys. Pick **All versions** for shared rules or an app version for release-specific rules. A version's rules replace the shared rules for that event; other events still inherit theirs. Parameter choices and counts follow the selected version. Review suggested mappings for known event shapes, preview counts and matching parameters before saving, and see warnings for overlapping rules. **Set up events with AI agent** and **Fill with AI agent** live here. |
| **API keys** | Create, copy and delete the game's collection keys. |
| **Game settings** | Game icon, game details, the [environment](#fixing-a-build-that-shipped-in-the-wrong-mode) each build reported, [analysis confidence](#analysis-confidence) overrides, archive (pause collection) and delete. |

**Game icons:** add one when registering a game or later in Game settings. Any image works; the browser crops it to a square 256×256 PNG before uploading, and it applies to both platforms of the game. Icons are stored in `data/icons/` (a deleted game's icon is moved to `data/deleted/` with it) and fall back to the game's initials when none is set.

To register the other platform of a game, use the **+ iOS** / **+ Android** link on the game card or in the sidebar: it pre-fills the name and bundle ID. Use exactly the same game name so the two versions are grouped.

Everything is computed live from the game's event database, in game time (`client_ts`, UTC). A player is identified by `user_id` when the game sets one, otherwise by the per-install `device_id`. Results are reused for 30 seconds in the browser; the ↻ button in the top bar refetches everything.

### Timeline highlights and conditional activity

The player's **Event Analysis** tab lists every unique event name and its call count, session count,
and first/last occurrence in the selected dates. Choose one session or all sessions, expand an event,
and select parameter values to narrow it down. Filters combine: for example, an ad type plus a
`shown` action separates ad shows from load requests. **Show in raw events** opens the exact call
in the timeline; **Highlight these events** turns the selection into an editable highlight.
Counts use all automatically loaded timeline pages from one snapshot and are marked incomplete
until loading finishes. Unique mapped levels count distinct level numbers, not attempts or wins.

In a player's **Raw events**, choose **Highlight timeline** and add named, colored highlights.
The simple editor starts with an event name and optional parameter details, all of which must match.
A sentence previews the rule, and its match count follows the chosen session. **Advanced groups**
supports nested **all (AND)** or **any (OR)** conditions, for example
`AD_ANALYSIS AND STAGE = Shown AND (LEVEL >= 5 OR PLACEMENT = Rewarded)`.
Comparisons include equals, not equals, contains, numeric comparisons, exists and is missing.
Names and values are case-sensitive for equality; contains ignores ASCII case. Numeric comparisons
accept numbers and valid JSON numeric strings. A missing parameter does not satisfy not-equals;
use **is missing** for that case.

The timeline stays complete in highlight mode. Each highlight shows its count, matching parameter
chips are marked, and overlapping highlights show separate labels. Use **Next / Previous** to wrap
through one highlight or all matching events, including across sessions. All counts cover the
selected date range; the browser loads additional pages automatically and labels incomplete
counts while loading. **Filter timeline** retains the simple text filter. Up to 20 highlights
are remembered per game in the current browser.

**Save rule** stores a named highlight in the game's database, shared with everyone who can access
the game. **Saved rules → Use rule** adds it to the active timeline highlights for any player,
including in another browser. Existing local highlights remain available and can be saved too.
Saved rules can be updated, saved under a new name, or deleted with confirmation; removing an
active highlight does not delete its saved rule. Up to 100 saved rules are allowed per game.

In **Event dictionary → an event → Activity**, use the same condition editor and **Apply conditions**
to get matching events, matching players, a daily chart and two averages: events per matching player,
and events per active player across all events in the selected days and filters (including zero-match
players). Events without a player identity count toward the event total only, never either average.
Conditions are remembered per event in the current browser. Groups support up to six levels and
100 conditions/groups overall.

Highlight setup, individual highlights, timeline sessions and conditional activity can be folded
using their section headings. Folded state is remembered in the browser; navigating to a matching
event automatically opens its session.

### Environments and filters

Every game page has the same filter bar: a days menu (presets, a calendar for any range, and ‹ › to step through time) and a **Filters** menu for environment, app version, build, country and platform. Each value in the menu shows how many players have it in the chosen days. Active filters show as chips you can click to remove, and they are remembered per game in your browser.

Opening the home address shows Games, with a **Continue where you left off?** toast offering to reopen this browser’s last page, including the selected level or player. This navigation memory is stored only in this browser, separately for each account and workspace. Direct links open the view they specify, and All games still opens the game list. Clearing site storage clears the remembered view.

**Editor and development data is hidden by default** ("Hide editor & development data" in the Filters menu). An event's environment is, in order of precedence:

1. the `environment` sent with its batch (`context.environment`) or event;
2. the environment recorded for its session from the `environment` param of that session's `session_start` event, so every event of a session is covered without the SDK repeating it;
3. `editor`, when the platform is `editor` (Unity Editor builds);
4. otherwise `unknown` (events from before environments existed).

Environments are stored per session in a `sessions` table in each game's database (existing data is backfilled from `session_start` events the first time the server starts).

#### Fixing a build that shipped in the wrong mode

If a published build was left in development mode, all of its players are hidden as test data. **Game settings → Environment** lists what each build (version and build number) reported, with its players and events. On a development row, **Count as production…** re-counts everything that build sent, now and in the future, as production; **Undo** puts it back. The stored events are never changed: the correction is applied when events are read, so the dashboards, home-page DAU, filters and export filters all follow it. Exports keep the original `environment` and list the corrections in `manifest.json` (`environment_fixes`) and `events.md`. Team leads and admins can make and undo corrections; every change is in the activity log.

**Game settings → Data by version** lists every app version with its players, events and first and last day seen. Team leads and admins can tick old versions and delete their events for good, typing the bundle ID to confirm (export first if you might need them). Raw events are otherwise never deleted; this is the one exception. Deletion runs in the background in short steps, so collection keeps working, and affected summaries catch up afterwards. The database file doesn't shrink: new events reuse the freed space. Starting and finishing a deletion are both in the activity log.

### Time zones

Dashboard days follow the **Local / UTC** switch in the filter bar (local is the default, remembered per game): a day is midnight to midnight in that zone, the per-day charts are grouped by it, and times in player stories use it. Exports, the Exports page and the activity log stay in UTC.

### Funnels

A funnel is two to a hundred steps. A step is an event name, optionally with a parameter condition: `=`, `≠`, `>`, `≥`, `<`, `≤`, `contains` or "any value" (numbers are compared numerically when both sides are numbers). Steps can have an optional name, and "Level steps…" adds Started/Completed steps for a range of levels in one go.

Each player (or each session, if you choose "Within one session") is matched against the steps in order, taking the first event that fits each step, using game time. Options:

- **Count:** per player across all their sessions, or within one session (each player's best session).
- **Finish within:** only count players who reach later steps within 15 minutes to 30 days of step 1.
- **Break down by:** environment, version, build, country or platform; shows conversion per segment, using each player's step 1 event.

The result shows how many players reached each step, the share of step 1 and of the previous step, the biggest drop, the time between steps (median and 90th percentile, with average, fastest and slowest on hover), and the time to complete the whole funnel. "N stopped here" lists up to 50 of the most recent players who stopped at a step, linking to their journeys. Results can be downloaded as CSV. Funnels can be saved by name (stored in the game's database, so they are the same on every device).

Limits: a funnel refuses ranges with more than 5 million matching events, and a player journey shows the first 5,000 events of the chosen days. Player and filter queries scan the chosen days, which is instant for typical data and may take seconds with millions of events.

### Level progression and updates

The table orders its main columns as **Start → Finish → Drop**, without a completion bar. Player popups close with the Close button, Escape, or a click on the background; clicks inside the popup and drags from inside to outside keep it open.

**Previous player / Next player** browse the current drilldown group and sort order without closing the popup or pane, including players not yet loaded in the table. The selected raw/info tab and dates stay unchanged.

**Jump to level**, 25/50/100/all row sizes and previous/next pages make long level lists easier to navigate. Table headings and level numbers remain visible while scrolling. Sorting and row size are remembered in this browser; **Save current view** also remembers filters and analysis settings. Saved views are browser-local, not shared with teammates.

The Levels page has four views: **Level Flow** (the summary numbers and the level table), **Occurrence & drop**, **Compare releases**, and **Compare player groups**. Only the open one shows, and the choice is kept in the address (`?view=compare`). A level link in Compare releases switches to Level Flow and jumps to that row.

**Occurrence & drop** answers "where do ads, powerups and fail reasons happen, and do they make players leave?" from the standard's `AD_ANALYSIS` Show, `POWERUP_ANALYSIS` Used and `FAIL_REASON` events. **Occurrence** shows, for each level, the share of its starters who met each ad (split by format or placement), powerup or fail reason, with how often per player in small type. **Drop by** picks one of them and compares players who met it with players who didn't, in percentage points, plus how many left right after it. *Left* is your choice: never started the next level, left the session (no next level started in that session, even if they came back later), or both side by side. An event belongs to the level it names; one that names none, such as an interstitial after a result, belongs to the level just played. The choices are remembered per game; the numbers use the same dates, filters and "New players" switch as the table. `GET /v1/games/{id}/insights/levels/features` returns the counts.

**Compare releases** shows Start, Finish and Drop side by side using the same dates and other filters. Its two release selectors replace the app-version filter only for the comparison. Drop change is expressed in percentage points, with distinct more-drop/less-drop labels; missing comparisons and small samples are explicit. Players can appear in both samples after replaying in another release, so this is an observational comparison, not a causal experiment.

**Compare player groups** opens with your saved shortcuts and reusable groups, with no built-in presets. Run a shortcut directly, or use saved groups with a different outcome. New/Edit opens a compact step-by-step editor for the population, early behavior, split and outcome. Saved definitions belong to the game; browser drafts and the last check stay local. Remove offers Undo. Compare first level-completion time, event exposure/counts, or recorded parameter values. Recent players without enough follow-up are still observing; absent completions, invalid values and outcomes before grouping remain explicit. Results show group sizes, reached counts, percentages, confidence intervals, the difference in percentage points, player examples and CSV export. Filters apply to players’ starting state and follow-up continues across updates. The split is exploratory and the comparison is observational. See [definitions, timing rules and API](docs/compare-player-groups.md).

The dashboard reuses identical read requests for 30 seconds, including analytical POST queries, with a bounded in-memory browser cache. Saving settings clears cached results. Initial loads use layout skeletons; refreshes on the main reports keep previous results visible with an updating label. A thin indeterminate bar tracks network activity, while form actions use a spinner. Errors appear beside the affected report or form; action-error notifications stay until dismissed. Requests time out after 60 seconds with guidance appropriate to reads or writes.

**New players · first session** (the switch above the level table) counts only players whose first event falls in the chosen dates and matches the filters, within the session of that first event. Starts, finishes, tries, fails and time are counted the same way as for everyone, and a drop is a first session that ended on the level: quit during it, or after finishing it. "Opened the game later" then says whether they had a second session by the end date.

Pages, panels, filters, player tabs and dialogs use short fades and movement, with subtle hover feedback. Animations and transitions are disabled when the device requests reduced motion.

Dates and filters select each level’s starting players. The analysis follows those same IDs through later events up to the selected end date, across app versions, builds and countries; environment and platform restrictions still apply. Recorded history before the date range helps distinguish returning players from players whose earlier history is unavailable. An upgrade from an untracked build cannot be identified with certainty and is never treated as proof of a new install.

Total drop is the number of selected starters without an observed next-level start, divided by selected starters. Its expandable breakdown includes no finish recorded, finished without a next start, and higher progress with a missing next-start event. Players with missing finish events who did start the next level count as continuing. Drop describes observations by the end date, not permanent churn. If the next numbered level has no observed starts, the comparison is unavailable, including at a possible final level.

Completion uses finishers from the selected starter cohort, so unrelated finish-only records cannot push completion above 100%. The API also returns raw finishers as `observed_completed`. Other attempt, failure and timing columns describe events matching the selected filters. Net gain/loss is a separate comparison of filtered start totals, not the matched-player drop. Every group is available in the drilldown and CSV.

The Retention page and navigation have been removed; old page links open Levels. The retention API remains available for existing clients.

### Analysis confidence

Small samples stay visible but are labelled, so a level with three players doesn't look like a finding. Each workspace has defaults (**Settings**, admin only) for the minimum number of players: **30** starters for a level and **30** for a funnel's first step. A game can override each of them in **Game settings** (lead or admin); leave a field blank to inherit. Levels and Funnels mark results below the threshold with "small sample". Levels counts only identified players (those with a `user_id` or `device_id`); events without either are mentioned in a note.

### Player information and device lookup

A player's **Player info** tab shows what the latest events say about them: version, build, platform, environment, country, device model, OS and screen. **Fetch device info** is an explicit, opt-in lookup: the server sends only the device model name (for example `SM-A525F`) to Wikipedia's public API and shows the hardware specifications it finds. Nothing is sent until someone presses the button, and nothing is stored.


## Standard event shapes and version mappings

For automatic detection, send one event per level moment: `level_started`, `level_completed`,
`level_failed` or `level_restarted`, with a numeric `level` parameter. Send `app_version` in the
event envelope, using the same version string throughout the release. The SDK's `session_start`
is recognised automatically.

Existing combined events also work. For example, `LEVEL_ANALYSIS` can send `{"Started": 3}`,
or `{"STATE": "Started", "NUMBER": 3}`. The latter also recognises Completed, Failed and
Restarted; `action` and `status` work in place of `STATE`, and `level` works in place of `NUMBER`.
Other shapes can be mapped explicitly with a parameter condition and a level-number parameter.
For the `STATE` format, map **only when STATE = Completed**, with the level number in **NUMBER**.
An unconditional completion rule would count starts and failures as completions too.

In Event setup, select a release to inspect only its parameters and counts and save rules for that
version. Those rules replace the shared rules **for that event and release**. Other releases and
other events retain their rules. Removing all of an event's rules for a release restores its
shared rules. Mappings apply consistently across all analytics pages and never rewrite raw events.

## Add AVN events with an AI agent

New games, or games whose events should be cleaned up, can use the **AVN events standard**: a
fixed set of event names, states and parameters (`LEVEL_ANALYSIS`, `AD_ANALYSIS`, `ECONOMY_ANALYSIS`,
`APP_ANALYSIS`, `TUTORIAL_ANALYSIS`, `POWERUP_ANALYSIS`, `SCREEN_ANALYSIS`, `IAP_ANALYSIS`,
`PLAYER_ANALYSIS`, `DEVICE_ANALYSIS`), so every game sends the same shapes. The standard is one
Markdown file: the built-in one is
[`avn_analytics/avn_events_standard/avn_events_standard.md`](avn_analytics/avn_events_standard/avn_events_standard.md),
next to `AGENT_PROMPT.md`, the prompt that adds it to a Unity game.

**Event setup → Add AVN Events** downloads `avn-events-setup.zip` with the prompt and the standard,
or copies the prompt. Unzip it in the game project's root and run the prompt with any coding agent.
The agent adds one file (`Assets/AVNEvents/AvnEvents.cs`) on top of the SDK package's helpers, keeps
existing analytics untouched, and writes `avn-events-profile.json` with the game's vocabulary and
anything it could not implement.

**Settings → Events standard** changes the standard for the workspace: **Upload .md** replaces it
(no commit or deploy needed), **Use built-in** goes back. The first line must name the version
(`# AVN events standard — version 5`) and each event is a `# EVENT_NAME` heading with `### State`
headings under it. Uploads and resets are in the activity log. Over the API:
`GET`, `PUT` (the file as the body) and `DELETE /v1/workspaces/{id}/standard`, and
`GET /v1/workspaces/{id}/standard/download`.

Nothing checks a game against the standard: while a game is in development its events change daily,
so the **Event dictionary** shows what it really sends and **Mappings** what the dashboards read. Two
things do follow from it:

- **Level mappings fill themselves in.** The first time a game sends `LEVEL_ANALYSIS` with a `STATE`
  and a `LEVEL_NUMBER`, Level started, completed, failed and restarted are mapped to it as the
  standard defines them, so the Levels pages work without setup. This happens once, and only when no
  event of the game is mapped to a level moment yet: hand-made mappings, and mappings you later
  remove, are left alone.
- **Update standard.** The SDK stamps each batch with the standard version the game follows. When a
  game's newest events follow an older version than the workspace's, its overview and Add AVN Events
  show a quiet *Update standard* notice (it can be dismissed). Everything keeps working meanwhile.
  Over the API: `GET /v1/games/{id}/standard`.

## Fill the dictionary with an AI agent

Describing every event by hand is slow, and the meaning of an event lives in the game's code. **Event setup → Fill Dictionary** turns that into three steps:

1. **Prepare.** Pick **Missing only** (events and parameters with no description yet) or **All events** (the agent may propose new text for ones already described); everything else is under **Advanced settings** with sensible defaults. Then download `avn-events.json` (the events and parameters that still need a meaning, with how often and as which types they were seen) and copy the generated prompt. Parameter values from real players are never put in the file.
2. **Run the prompt** in your game's repository with any AI agent. It reads the code and fills only the `proposed` part of each event: a description, parameter descriptions, a `confidence` (`certain` / `inferred` / `unknown`) and a `source` (`path/File.cs:123`). It may add events found in the code that were never received, and lists names it cannot resolve.
3. **Upload and review.** Every text the agent wrote is listed against the live dictionary, with what it would replace and what is flagged. **Approve all** imports them in one click, or tick single texts (or whole events) and **Approve selected**. Names that only differ from an existing event by case or punctuation start unticked. Nothing is written until you approve, and what is written is exactly what was shown: if the dictionary changed while you reviewed, nothing is saved and the review refreshes.

What an import may do is set by the import rules, which travel inside the file and can be changed at upload time:

| Rule | Options (default first) |
|---|---|
| Existing text | only fill blanks · also replace unconfirmed AI drafts · replace existing text |
| Fields | descriptions, parameter descriptions |
| Events covered | still need a description · all · only a list or prefixes; optionally only events sent in the last N days, never-received events found in code, hidden events |
| Writing | language, length (one sentence / concise / detailed), longest description, a note about the game, list the values a parameter takes |
| Code hints | folders to look in or skip, your own wrappers around `LogEvent` |
| Quality | minimum confidence (inferred / certain), ignore text with no `source` |
| Safety | land as drafts (default) or confirmed, refuse to replace more than N existing texts (25), warn or reject names that only differ from an existing event by case or punctuation, flag parameter types that disagree with the data |

Always true, whatever the rules: an import never deletes an event or a parameter, never touches story rules, hidden state or mappings, and can be undone from the import history (texts someone edited since are kept). Imported text is an **AI draft** until a person confirms it (by editing the text, or through the confirmation API); provenance is retained in `events.md`, so downstream analysis agents know they are unconfirmed.

## NutBot

NutBot is a chat assistant on every game page. You ask in plain words ("where do players drop off in the first ten levels?"); it runs funnels, follows journeys, reads player stories and level numbers, and answers with the real figures. It can also save a funnel or rename events in the dictionary, but only after you say yes, and only for people who may change things. When it builds a funnel or finds a player worth reading, it adds a button that opens it in the dashboard.

**How it works.** For each message the server starts a local AI agent (Claude Code, Codex or OpenCode) through its [Agent Client Protocol](https://agentclientprotocol.com/) adapter and gives it this app's tools over MCP. The agent's own tools (shell, files, web) are switched off and every other permission it asks for is refused, so it can only call the tools below; each one runs as the person who asked and only sees the games they may see. Answers stream back to the browser. The agents use your own subscriptions or keys; the server needs no API key of its own.

| Tool | What it does |
| --- | --- |
| `get_context`, `list_events` | The game, the dashboard's range and filters, the event dictionary, the events and parameters seen. |
| `get_overview`, `get_level_progress` | Totals, DAU/WAU/MAU and breakdowns; per-level completion, tries, time and where players stop. |
| `run_funnel`, `get_journeys`, `list_journey_players` | Funnels and the journeys between two steps, and who took them. |
| `get_player_story`, `find_players` | A player's sessions in readable lines; player search. |
| `get_player_events`, `get_player_levels`, `compare_player` | One player: their events counted like the player page's Event Analysis (per event, per parameter value), their levels (tries, fails, time, stuck or passed), and where they rank against other players. |
| `get_level_detail`, `get_exits`, `compare_cohorts` | One level in depth (who left, who got stuck, what they did last), where players stop across the game, and two groups of players side by side. |
| `compare_player_groups`, `list_saved_groups`, `propose_player_groups` | Split new players by an early behaviour (time to finish a level, how often they saw an event, a recorded parameter) and compare who reaches a later outcome, with intervals; read the game's saved groups and checks; open or save a comparison from a card. |
| `get_behaviour` | What players do beyond the levels: how many use each event and how often, common sequences, loops, dominant parameter values and this week against last. |
| `get_level_features`, `get_event_activity`, `get_retention`, `compare_segments` | Ads, fail reasons and power-ups per level with who left after them, how many players did an event and on which days, retention, and countries, platforms or versions side by side |
| `propose_players_view`, `propose_funnel`, `propose_highlight`, `propose_level_view`, `explain_conditions` | Build rules, a funnel, a highlight or a levels view for you as a card; nothing changes until you press **Apply** (or you set NutBot to apply itself, with Undo). |
| `propose_report` | Offer findings as a report card; it is saved only when you press Save. |
| `save_funnel`, `set_event_label` | Change data. Need a team lead or admin, and a yes from the user. |
| `show_in_dashboard` | Adds an "open this" button to the answer. |

**Skills and reports.** Type `/` in the panel for the prepared reviews: `/level-review 12` (where players leave level 12 and why), `/player-review` (the open player), `/exits` (where players stop) and `/digest` (what players have been doing lately) and `/release-check` (the latest build against the one before). Each one is a markdown file in `avn_analytics/nutbot_skills/` with a short header, so you can add your own. **Reports** keep findings per game. NutBot never saves one by itself: the reviews end with a report card, and it is saved only when you press **Save** (also when NutBot is set to apply page cards straight away). You can also save the newest answer with *Save as report*, reopen reports from the Reports view, and pin a report's headline figure to the game's Overview.

**The panel.** The conversation fills the panel; its header has **Chat history**, **Reports** and **Settings**, each a view above the message field (which always stays visible). The header's first button, at the side away from the screen edge, **pins or unpins** it, like Zen's sidebar: pinned, it is docked and the page makes room beside it; unpinned, it floats over the page, hides when the mouse moves away from it (or you use the page behind it) and shows again when the mouse rests on the screen's right edge. A half-typed message keeps it open. On touch screens a **Hide** button puts it away. The NutBot button in the top bar, Ctrl+J and Escape open and close it either way. **Wider** gives a roomier panel over the page for long answers. Typing **@** (or pressing **+**) edits what NutBot is told for the next question: the page, the dates (*Today* to *Last month*), the version, and leaving the open player out or putting it back. A player opened from Players is a page of its own, so the panel stays beside it; the open player is in the "Looking at" row and the line under each answer names the player it was about.

**Chats.** Every chat is kept on the server, per game and per person: the history view lists your recent chats, reopens, renames and deletes them (Undo for a day). A follow-up message continues the agent's own transcript; when the agent cannot (its transcript is gone, or you switched agent), the chat is rebuilt from the saved record, so nothing is lost. `AVN_NUTBOT_KEEP_DAYS` removes old chats (default: keep). Admins see that chats exist in the usage view, not their contents; an admin can open the trace of their own chats (every tool call with its input and output) to see why an answer went wrong.

**Models, effort and limits.** Settings list only the models each agent reports for the account signed in on the server (nothing is added from a built-in list); `AVN_NUTBOT_HIDE_MODELS` hides more, for example models your plan can't use. The configured default (`AVN_NUTBOT_*_MODEL`) is used when the agent offers it, otherwise the agent's own. When the chosen model has effort levels (Claude's *Effort*, Codex's *Reasoning effort*), an **Effort** choice appears; *Default* leaves the agent's own. Settings also show each agent's allowance windows (5 hours, week) and when they reset, as far as the agent reports them; a warning appears before an answer when a window is past `AVN_NUTBOT_LIMIT_WARN` percent. Answers show no token or cost figures. When a chat's context gets heavy, the last answer says so with a link to start a new chat.

**Who can use it.** An admin sets this per workspace on the **Workspaces** page: *Admins only*, *Admins + leads* (default) or *Everyone in it*. People without access see NutBot locked. Messages are limited per person per day (`AVN_NUTBOT_DAILY_LIMIT`), one answer runs at a time per person, and each answer is stopped after `AVN_NUTBOT_RUN_SECONDS`. Starting a chat and every change NutBot makes go in the activity log.

**Setting it up.** The adapters (and the Claude Code, Codex and OpenCode binaries they bring) are built into the image, pinned in `deploy/nutbot/package.json`. Sign in the agents you want, once, with their home at `data/nutbot/home`:

- **Claude:** run `claude setup-token` on a machine where you are signed in and put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`; or sign in inside the container: `docker compose exec -it admin sh -c 'HOME=/data/nutbot/home /opt/nutbot/node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude auth login'` (`-arm64` on ARM hosts).
- **Codex:** `docker compose exec -it admin sh -c 'HOME=/data/nutbot/home CODEX_HOME=/data/nutbot/home/.codex /opt/nutbot/node_modules/.bin/codex-acp cli login --device-auth'`, or put `OPENAI_API_KEY` in `.env`.
- **OpenCode:** `docker compose exec -it admin sh -c 'HOME=/data/nutbot/home /opt/nutbot/node_modules/.bin/opencode auth login'`, and set `AVN_NUTBOT_OPENCODE_MODEL` (for example `anthropic/claude-sonnet-5-5`).

Then open **Workspaces** and choose who may use it. The panel's Assistant list shows which agents are signed in. To run other adapter builds than the image's, see `deploy/nutbot.compose.example.yaml`. Don't point NutBot at an agent that keeps a shell.

## Read-only MCP server

Any MCP-capable agent (Claude Code, Codex, Cursor, the Claude app, ...) can read a game's analytics through `POST /mcp` on the admin service. Nothing it can call changes data: the server serves a fixed list of read tools (the ones NutBot uses to look things up, plus `list_games`), each marked `readOnlyHint`; NutBot's tools that save, edit or build cards for the website are not on it.

**Keys.** An admin makes keys on the **Agent access** page (in the account menu, next to Team): a key has a name, then the workspaces and/or single games it may read (a workspace includes games added to it later). The key text stays visible to the admin, so it can be copied again and shared. A key can be switched off, regenerated (the old text stops working) or deleted. The page shows each key's reach, call count and last use, with a Connect button that walks through adding it to the Claude app or ChatGPT, each value copied on its own (the key is masked on screen; Copy copies all of it). A key is limited to `AVN_MCP_CALLS_PER_MINUTE` calls a minute. Key changes go in the activity log; individual calls do not.

**Connecting.** The Connect dialog covers two apps:

- **Claude app** (web, desktop, phone): Settings → Connectors → Add custom connector. Name `AVN Analytics`, server URL `https://<your host>/mcp`, Authentication **No sign-in**, and under Request headers a header named `Authorization` with the value `Bearer avn_mcp_...`. In a chat, turn AVN Analytics on from the tools menu.
- **ChatGPT** (web): its custom MCP servers offer only OAuth or no authentication, with no header field, so it uses a link with the key in the path, `https://<your host>/mcp/avn_mcp_...`. The link is off for every key until the admin allows it (Connect offers it in one click); the link is then the password and can appear in proxy logs. Plugins → + → Add custom MCP server, name `AVN Analytics`, Server URL = the link, Authentication **No authentication**, then Create as a plugin; in a chat, type `@` and pick it. The ChatGPT plan or workspace has to allow custom MCP servers.

Any other MCP client works the same way with the `Authorization: Bearer` header, which is what the MCP specification prescribes. A key is never accepted in a query string. Set `AVN_PUBLIC_MCP_URL` to the address people outside should use; it is what the dialog shows.

**Exposing it.** `/mcp` carries its own login, so it can be reachable from outside while the rest of the admin service stays private: let `/mcp` and `/mcp/*` through the gateway in front of the admin service (like `POST /v1/events` on the collection service) and keep everything else behind it. Set `AVN_MCP=false` to remove the endpoint.

**Query limits.** The connector runs one game query at a time across all keys by default. Extra queries get a busy response they can retry, and `list_games` and the tool list stay available. Game queries use the same read deadline as the dashboard and stop when the HTTP client disconnects.

**Tools** (45). Start with `list_games`, then `get_game_setup` (what the game sends and which tools have data), `get_data_health` (is data still arriving) and `get_analysis_guide`. Then, per game:
- Overall: `get_overview`, `list_events`, `get_sessions`, `get_retention`, `get_event_activity`, `compare_segments`, `compare_versions` (two app versions side by side).
- Levels: `get_level_progress`, `get_exits`, `get_level_detail`, `get_level_features`, `get_level_attempts` (one level's tries, joined by attempt), `get_level_designs` (a design reused at many level numbers).
- Funnels and paths: `run_funnel`, `get_journeys`, `list_journey_players`.
- Players: `find_players`, `get_player_profile`, `get_player_story`, `get_player_levels`, `get_player_events`, `get_player_raw_events`, `compare_player`, `compare_cohorts`, `compare_player_groups`, `get_behaviour`.
- Ads: `get_ad_revenue` (impressions, revenue, eCPM, ARPDAU), `get_ad_health` (loads, fill, show failures, common errors), `get_ad_serving` (asked for, shown, held back and why, pacing), `get_ad_impact` (leaving the app on ads, retention by first-day ad exposure).
- Acquisition: `get_acquisition` (installs and early behaviour by media source, campaign, channel, creative or site), `get_ltv` (ad revenue per player by day since install).
- Game systems: `get_economy` (coins; power-ups), `get_onboarding` (tutorials, first session), `get_store` (screens, purchases), `get_stability` (how the previous run ended: crashes, ANRs, memory kills).
- Anything else: `count_events` counts, sums or averages any event, filtered by parameter tests and grouped.
- Saved: `list_saved` (funnels, player groups, highlights, reports), `get_report`, `explain_conditions`.

Most of the tools above that read events take a `segment`: install-source words, `unattributed`, or players who ever sent a given event or parameter value (a tool's schema says whether it takes one). A tool says so when the game doesn't send the events it needs.

Requests default to the last 30 days with editor and development builds left out; a tool that gets no `game_id` uses the key's only game or asks for one.

## Exporting data

Each export is a ZIP containing:

- `events.parquet`: one row per event with typed columns (best for analysis tools; params flattened to `param_<name>` columns).
- `events.jsonl.gz`: the same events as JSON lines, ordered by time and `event_id`.
- `events.md`: a data dictionary of every event name, its parameters (observed types plus the descriptions you registered) and the SDK-generated events. Handing this to an AI agent greatly improves its answers.
- `ANALYSIS.md`: a guide for AI assistants working with the export.
- `manifest.json`: period, filters, counts and ordering.

```bash
curl -H "Authorization: Bearer $AVN_ADMIN_TOKEN" -o export.zip \
  "http://127.0.0.1:8101/v1/games/$GAME_ID/export?date=2026-10-04&period=week&basis=client_ts"
```

On the **Exports** page the days and filters work exactly as in the dashboards, with a live count of the events that will be exported. Over the API, `period` is `day`, `week` (Monday start), `month` or `custom` (with `end_date`, up to 366 days), all in UTC. The filter parameters `env`, `not_env`, `version`, `build`, `country` and `platform` can be repeated, for example `&not_env=editor&not_env=development`. `basis` is `server_ts` (arrival time, the default) or `client_ts` (when it happened, useful for events delivered late after offline play). Use the **Event dictionary** page of the website, or `PUT /v1/games/{id}/dictionary/{event}`, to describe each event.

Query an export with DuckDB without loading it into memory:

```sql
SELECT name, count(*) FROM read_json_auto('events.jsonl.gz') GROUP BY 1 ORDER BY 2 DESC;
```

Treat event text as untrusted data when giving exports to AI agents.

## Reliability

**Client:** every event is written to a local file before anything else; a batch is deleted only after the server acknowledges it; one request is in flight at a time (50 events per batch by default); flushes happen when a batch fills, every 2 minutes by default (configurable), and on app pause or launch; request bodies are gzipped and carry the shared context (device, user, session, build) once per batch instead of per event, which cuts upload size roughly 5x; failures are retried with exponential backoff and jitter and honor `Retry-After`; invalid batches are split to isolate and quarantine the bad event; the on-disk queue is capped (10,000 events or 5 MB).

**Server:** inserts are idempotent on `event_id`, responses are sent only after the database commit, oversized or malformed batches are rejected whole, and SQLite runs in WAL mode with full synchronous writes.

| Condition | Status | Client behavior |
| --- | --- | --- |
| Committed batch (including duplicates) | 200 | Remove from the local queue |
| Invalid JSON or schema | 400 | Split and quarantine, never retry forever |
| Missing, wrong or deleted key | 401 | Retry rarely |
| Body over 1 MiB or batch over 500 events | 413 / 400 | Reduce batch size |
| Unsupported `Content-Encoding` (only identity and gzip are accepted) | 415 | Send plain or gzip JSON |
| Corrupt gzip, or a body that inflates past the size limit | 400 / 413 | Fix or reduce the batch |
| Per-key rate limit | 429 | Honor `Retry-After`, back off with jitter |
| Database failure | 503 | Honor `Retry-After`, keep the queue |

## Admin API

Every private endpoint needs `Authorization: Bearer $AVN_ADMIN_TOKEN` . Register a game; the raw key is returned **once**:

```bash
curl --fail-with-body http://127.0.0.1:8101/v1/games \
  -H "Authorization: Bearer $AVN_ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"My Game","bundle_id":"com.example.mygame","platform":"android"}'
```

Bundle ID plus platform is unique; register iOS separately for a separate database. Send a test event:

```bash
curl --fail-with-body http://127.0.0.1:8100/v1/events \
  -H "X-API-Key: $GAME_KEY" -H 'Content-Type: application/json' \
  -d '{"events":[{"event_id":"5ef8a227-1206-4715-b46a-79521b21494e","name":"level_complete",
       "params":{"level":3},"device_id":"install-id","session_id":"s1","app_version":"1.0.0",
       "build":"1","platform":"android","client_ts":"2026-10-04T09:00:00Z"}]}'
```

| Operation | Endpoint |
| --- | --- |
| List / register games | `GET` / `POST /v1/games` (`?workspace=<id>`, `workspace_id` in the body) |
| List / issue keys | `GET` / `POST /v1/games/{id}/keys` |
| Delete key | `DELETE /v1/games/{id}/keys/{key_id}` |
| Set / read / remove game icon | `PUT` (raw PNG body, 16–1024 px, up to 512 KB) / `GET` / `DELETE /v1/games/{id}/icon` |
| Define / read event dictionary | `PUT /v1/games/{id}/dictionary/{event}`, `GET /v1/games/{id}/dictionary` |
| Fill the dictionary with an AI agent | `POST /v1/games/{id}/dictionary/import/prepare` with `{"options": {...}}` returns the `avn-events.json` template and the agent prompt; `POST /v1/games/{id}/dictionary/import` with `{"file": {...}}` is a dry run, and the same body plus the returned `preview` applies exactly what was previewed (optional `options` override the file's, `exclude` lists events, or single texts as `event/description` and `event/param:name`, to leave out); `GET …/dictionary/imports`, `POST …/dictionary/imports/{batch}/undo`, `GET …/dictionary/drafts`, `POST …/dictionary/{event}/confirm`. See [Fill the dictionary with an AI agent](#fill-the-dictionary-with-an-ai-agent) |
| Events with counts, one event's activity | `GET /v1/games/{id}/insights/events?start=…&end=…`, `GET /v1/games/{id}/insights/events/detail?name=…&start=…&end=…` (accept the filter parameters) |
| Conditional event counts and per-player averages | `POST /v1/games/{id}/insights/events/activity` with `{name, start, end, filters?, timezone_offset_minutes?, conditions?}`. A group is `{match: "all"\|"any", conditions: [...]}` containing groups or tests `{field: "event"\|"param", param?, op, value}`. Operators: `eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`, `exists`, `missing` (event names support the first three). Omit conditions to count all occurrences of the named event. Returns `events`, `players`, `identified_events`, `anonymous_events`, `active_players`, `per_matching_player`, `per_active_player`, `days`. |
| Are the mappings in good shape | `GET /v1/games/{id}/mappings/status` returns `{ok, has_events, issues: [{kind: "missing"\|"silent", concept, label, used_by, event?}]}` |
| Mappings: what is understood, set, preview | `GET /v1/games/{id}/mappings?version=1.0`, `PUT /v1/games/{id}/dictionary/{event}/mappings` with `{"canonical": [{"action": "level_started", "param": "mode", "op": "eq", "value": "normal", "number_param": "Stage", "app_version": "1.0"}]}` (replaces the event's mapping rules; the event needn't have a description), `POST /v1/games/{id}/mappings/preview` with `{"event": …, "rule": …}`. Actions: `session_start`, `level_started`, `level_completed`, `level_failed`, `level_restarted` |
| Arrival counts | `GET /v1/games/{id}/health?date=2026-10-04&period=week` (accepts the filter parameters) |
| Download export | `GET /v1/games/{id}/export?date=2026-10-04&period=day&basis=client_ts` |
| Filter menu values (with players and events per value) | `GET /v1/games/{id}/insights/facets?start=2026-10-01&end=2026-10-31` |
| Overview numbers | `GET /v1/games/{id}/insights/summary?start=…&end=…` (accepts the filter parameters) |
| Event and parameter catalog | `GET /v1/games/{id}/insights/catalog?start=…&end=…` |
| Run a funnel | `POST /v1/games/{id}/insights/funnel` (steps, `scope`, `window_hours`, `breakdown`, `filters`) |
| Sessions | `GET /v1/games/{id}/insights/sessions?start=…&end=…` (length, endings, why players left, why the previous run ended, data quality by version) |
| Players / one player's events | `GET /v1/games/{id}/insights/players?start=…&end=…`, `GET /v1/games/{id}/insights/journey?player=…&start=…&end=…&offset=0` (each event carries its `event_id` and, for level events, its `level`; the first page also has `sessions`, how each session stands: status, how it ended, play time and time away; up to 5,000 events per page; when `truncated` is true, advance `offset` by the number returned and pass the response's `snapshot` on subsequent pages so incoming events cannot shift the results) |
| Saved funnels | `GET` / `POST /v1/games/{id}/insights/funnels`, `PUT` / `DELETE /v1/games/{id}/insights/funnels/{funnel_id}` |
| Saved timeline highlights | `GET` / `POST /v1/games/{id}/insights/highlights`, `PUT` / `DELETE /v1/games/{id}/insights/highlights/{rule_id}` (`name`, `color`, `conditions`; game access required) |
| Retention cohorts | `GET /v1/games/{id}/insights/retention?start=…&end=…` (accepts the filter parameters) |
| Level progress | `GET /v1/games/{id}/insights/levels?start=…&end=…` (`scope=all` or `first_session`; optional `exclude_returners=true` excludes observed returners from the entire player group; also supported by `/insights/levels/features` and `/insights/levels/players`; accepts the filter parameters) |
| Player information, device specs | `GET /v1/games/{id}/insights/device-specs?player=…` (contacts Wikipedia; only when called) |
| Analytics processing (global admin) | `GET` / `PUT /v1/admin/analytics-worker`; PUT `{"desired": "running"}` or `{"desired": "stopped"}`; status separates desired, acknowledged state, heartbeat, progress and errors |
| Slow-read hint for an authorized game | `GET /v1/games/{id}/insights/processing` returns only `{paused}` |
| Analysis confidence thresholds | `GET` / `PATCH /v1/workspaces/{id}/analytics-thresholds` (admin), `PATCH /v1/games/{id}/analytics-thresholds` (lead, admin; `null` inherits) |
| Players behind a level | `GET /v1/games/{id}/insights/levels/players?start=…&end=…&level=20&group=left` (`total_drop`, `left`, `finished_stopped`, `unknown_progress`, `kept_going`, `returning`, `missing_history`, `stuck`, `started`; also `scope`, `last_action` (one of the returned `last_actions`), `sort`, `offset`, `limit`, and the filter parameters) |
| Environment fixes (lead, admin) | `GET` / `POST /v1/games/{id}/environment-fixes`, `DELETE /v1/games/{id}/environment-fixes/{fix_id}`: count what a build reported as `development` as `production`, without touching stored events |
| Who am I, my workspaces and roles | `GET /v1/me` |
| Workspaces (admin) | `GET` / `POST /v1/workspaces`, `PATCH /v1/workspaces/{id}`, `DELETE /v1/workspaces/{id}?confirm=<name>&move_to=<id>` (or `&delete_games=true`) |
| Move a game (admin) | `POST /v1/games/{id}/move` with `{"workspace_id": …}` |
| People (admin) | `GET` / `POST /v1/team`, `PATCH /v1/team/{email}`, `DELETE /v1/team/{email}?workspace_id=…`, `GET /v1/audit` |
| Who can see a game (admin, lead) | `GET` / `PUT /v1/games/{id}/access` |
| API schema | `GET /openapi.json` |

The filter parameters are `env`, `not_env`, `version`, `build`, `country` and `platform`; each may be repeated. The `insights` endpoints also take `tz_offset` (minutes east of UTC, default 0), which moves day boundaries to that zone; the website sends the browser's offset when "Local" is chosen.

A batch may carry a shared `context` (`user_id`, `device_id`, `session_id`, `app_version`, `build`, `platform`, `environment`) that the server merges into each event; an event's own value wins. The context may also carry `standard` (string) and `standard_version` (integer): the events standard the batch follows, stored with each event and absent on older SDKs. A context field the server doesn't know is ignored, never a 400, so a newer SDK can't lose data to an older server; the events themselves are strict. Stored rows always have the full envelope. Requests may be gzipped (`Content-Encoding: gzip`); the body limit applies both before and after inflating.

Event names start with a letter and contain letters, digits or underscores (80 max). Parameters allow at most 50 string or number values; no nesting, null, boolean, NaN or infinity. Strings are limited to 1,024 characters and integers to signed 64 bits. Unknown envelope fields are rejected so typos do not silently lose data.

## Security notes

**Usage privacy.** The admin-only Usage page records who looked at which game, the route or tool,
filter names, timing, and outcome. It omits player IDs, filter values, searches, and question text.
By default, UTC daily rollup removes identities and request details after 45 days and keeps daily
counts and timings.

- With team access on, every admin endpoint checks the caller's role and game access on the server; hiding buttons in the website is only a convenience.
- The API key ships inside the game build, so treat it as an **identifier, not a secret**. Protect the endpoint with rate limits (120 requests per key per minute by default) and body limits, and add edge rate limiting.
- Keys are random 256-bit values. Authorization checks a SHA-256 hash, but the dashboard also keeps each new key's full value in the registry so it can be copied again later, so anyone with access to the dashboard or to `data/registry.sqlite3` can read the keys. Keys created before this was added have only a hash and cannot be copied; create a new key if you need one. Deleting a key removes it entirely, and a deleted key is rejected with 401. Events belong to the game, not to the key, so deleting a key never touches collected data.
- Only `POST /v1/events` should be reachable publicly. The management website and admin API stay on a private port, protected by an admin token or by whatever sits in front of it (a VPN, SSH forwarding, or an access gateway such as Cloudflare Access).
- Use random installation IDs, not hardware identifiers, and update your store privacy disclosures if you collect device, user or country data.

## Ads and Acquisition

Two pages for games that send ad and attribution events (`AD_ANALYSIS` with Show, Revenue,
Closed, Failed and Blocked, `AD_HEALTH_ANALYSIS` snapshots and `ATTRIBUTION_ANALYSIS` Install).
A game that doesn't send them gets a sentence saying so, not zeros. Money is USD.

**Ads** answers what ads earn (by format, network, placement, ad unit, country, version or day,
each split once more), how many ads the game wanted and how many it showed (with what held them
back: the game's own rules, or no ad ready), whether the networks loaded them and how long loads
took (only where the ad plugin reports `Loaded` with `LOAD_MS`), what each rewarded placement
earns, and which creatives players leave on: the share of a creative's shows after which no
level was played in that session, against the same share over every creative, for creatives
shown at least 30 times. Players whose last events never arrived count as having left, so the
gap to the usual share is what points at a creative.

**Acquisition** groups players whose first open is in the range by campaign, media source or
channel: installs, day 1/3/7 retention and ad revenue per install by day since install. With a
cost endpoint (`AVN_COST_API_URL`) it adds cost, cost per install and return (revenue per
install / cost per install), install-day cohorts per campaign, and return goals ("by day 7,
cover 75% of the cost") set on the page, for the game and per campaign.

The attribution service counts every install; this app only sees players on a build that sends
AVN events. So cost per install divides by the service's installs, return uses the revenue per
player this app sees, and each row shows the share of the service's installs seen here. Players
whose ad click is older than the game's first AVN data (or more than 7 days before their first
open) updated into such a build rather than installed it, and are left out of value and return.
The cost endpoint's days may be in another time zone and its newest days still grow, so the last
four days are marked not final.

The cost endpoint is asked at most every 3 hours per game, when a page needs it, and its rows are
kept so the page still has costs when it is down. A game is known to it by its bundle ID on
Android; an iOS game needs its store ID (such as `id123456789`), set on the Acquisition page. An
endpoint that refuses a game makes the page say cost isn't available for that game.

## Backfill SQLite events to ClickHouse

With the ClickHouse connection settings exported and `AVN_DATA_DIR` pointing to the server's
SQLite data, run the backfill using the same Python environment as the app:

```bash
python -m avn_analytics.ch.backfill --game GAME_ID --pause-ms 100
python -m avn_analytics.ch.backfill --all --verify-only
```

Use `--all` to copy and verify every registered game, smallest SQLite database first. Each game
copies through the last row present at the start of its pass. Re-running resumes from the last
acknowledged block and picks up later arrivals. Avoid SQLite compaction and game-data deletes
during the migration so the source row IDs and events stay stable.

Verification reports game totals and UTC-day totals in both stores and exits with status 1 on
any mismatch. It compares event, player and distinct event-ID counts, the first and last client
times, and the sum of numeric `LEVEL_NUMBER` values. It also reports SQLite database and ClickHouse
event-part sizes. Live ingest can briefly put one store ahead of the other, so use a quiet window
for the final comparison. Unparseable or out-of-range client times use the original receipt
time in ClickHouse and verification, and the original text is retained with the ClickHouse event.

## Configuration

To try the ClickHouse foundation with Compose, set both ClickHouse passwords in `.env` and
enable the `clickhouse` profile. Start the service and wait for its health check before
setting `AVN_CLICKHOUSE_URL` for the apps. The bundled service uses the default user names.
Analytics reads still use SQLite. Set `AVN_EVENTS_STORE=both` on ingest to collect the same
events in both databases during the migration. Local tests start their own ClickHouse using
the binary cached by
`scripts/setup.sh`.

To switch the app records, stop the writers and run
`python -m avn_analytics.ch.copy_records` with the SQLite source in `AVN_DATA_DIR` and the
ClickHouse destination configured. The command copies and verifies the records. Run it with
`--verify-only` to compare without writing. Once verification passes, set
`AVN_RECORDS_STORE=clickhouse` for the admin, ingest and worker processes. The setting is
independent of `AVN_EVENTS_STORE`. See [the records plan](docs/clickhouse/RECORDS.md) for
coverage and the write order.

Environment variables (see `.env.example`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `AVN_DEPLOY_SSH` | unset | SSH destination for owner deploy commands. Defaults to this checkout’s `avn.deploySSH` Git setting when present |
| `AVN_DEPLOY_REMOTE_ROOT` | `/opt/docker/avns_apps` | Parent of the remote deployment’s `avn-analytics` directory |
| `AVN_ADMIN_TOKEN` | none | Admin API bearer token (32+ characters, required for the admin service) |
| `AVN_DATA_DIR` | `./data` | Where databases are stored |
| `AVN_CLICKHOUSE_URL` | Empty | Enables ClickHouse and its schema migrations. Use an HTTP(S) origin. The bundled service is available at `http://clickhouse:8123` on its internal Compose network |
| `AVN_EVENTS_STORE` | `sqlite` | Ingest event destination. `both` keeps SQLite authoritative and logs ClickHouse failures. `clickhouse` writes events and ingest tallies to ClickHouse and returns 503 on storage failure. Set `AVN_CLICKHOUSE_URL` for either ClickHouse mode |
| `AVN_READS` | `sqlite` | Where page and tool reads go. `clickhouse` answers every page already moved to ClickHouse from it (needs `AVN_CLICKHOUSE_URL` and events copied there); pages not moved yet keep reading SQLite |
| `AVN_RECORDS_STORE` | `sqlite` | Store app records in SQLite or `clickhouse`. ClickHouse mode requires `AVN_CLICKHOUSE_URL` |
| `AVN_CLICKHOUSE_USER` | `avn_app` | ClickHouse writer and migration user |
| `AVN_CLICKHOUSE_PASSWORD` | Empty | Password for the ClickHouse writer. Required by the bundled service |
| `AVN_CLICKHOUSE_READ_USER` | `avn_read` | ClickHouse read-only user |
| `AVN_CLICKHOUSE_READ_PASSWORD` | Empty | Password for the ClickHouse reader. Required by the bundled service |
| `AVN_CLICKHOUSE_DATABASE` | `avn_analytics` | Database the application creates and migrates |
| `AVN_CLICKHOUSE_BIN` | `~/.cache/avn-analytics/clickhouse-26.9.19.9/clickhouse` | Local setup and test binary path. The default follows `XDG_CACHE_HOME` when set |
| `AVN_QUERY_SECONDS` | `120` | Positive per-query time limit for ClickHouse reads, in seconds |
| `AVN_QUERY_MEMORY` | `1073741824` | Positive per-query memory limit for ClickHouse reads, in bytes |
| `AVN_REQUESTS_PER_MINUTE` | `120` | Per-key rate limit |
| `AVN_READ_CACHE_SECONDS` | `60` | How long a slow dashboard answer (Overview, Players, Levels, Funnels and the filter menus) is reused, so coming back to a page is instant. New events appear once it has passed; a change to the event dictionary, an environment fix or the analysis thresholds shows at once. `0` turns it off |
| `AVN_USAGE_DAYS` | `45` | UTC days of detailed usage for admins. Older days keep daily totals only |
| `AVN_RAW_RETENTION_DAYS` | `0` (off) | Days to keep raw events in SQLite by server receive time. Global admins can override per game. Example `45` |
| `AVN_ARCHIVE_DIR` | Empty | Directory containing the owner-created `.avn-archive` marker, writable by the worker and readable by admin. Required for retention |
| `AVN_READ_DEADLINE_SECONDS` | `120` | Time limit for dashboard reads (including mapping status), external MCP reads and each NutBot tool call. Dashboard and external MCP reads stop on HTTP disconnect. NutBot tools stop when the answer ends. `0` disables the per-read deadline |
| `AVN_FREEFORM_MAX_DAYS` | `90` | Most days a NutBot / MCP question that needs ordered raw events across many players (funnel, journeys, behaviour, free-form player conditions, cohort comparisons) reads. A longer range is cut to its last this many days and the answer says so; `1`-`366` |
| `AVN_WAL_CHECKPOINT_SECONDS` | `300` | How often the worker attempts to checkpoint and truncate each game's write-ahead log (`-wal`) and the registry's log |
| `AVN_WAL_CHECKPOINT_MB` | `256` | The worker attempts a checkpoint sooner when a `-wal` file exceeds this size in MiB. It logs SQLite's busy flag and page counts when a reader or writer blocks the checkpoint, then retries |
| `AVN_WORKER_REST_MS` | `100` | A short rest after each piece of worker work so readers can drain and the checkpoint can get through. `0` turns it off |
| `AVN_WORKER_SNAPSHOT_SECONDS` | `30` | Maximum age of a worker read snapshot |
| `AVN_LONG_READ_SECONDS` | `60` | Warn once for each database connection open longer than this, with its route, tool name or opening stack. It measures how long the connection is open, not how long a read transaction lasts, so an idle open connection is reported too. `0` turns it off |
| `AVN_ANALYTICS_READ_MODE` | `facts` | `facts` reads checked analytics facts and falls back to raw events for incomplete games. `legacy` always reads raw events. Set `AVN_ANALYTICS_READ_MODE=facts` in `.env` before deploying this release if you used `prepared`. A leftover `prepared` setting uses `facts` and logs one warning per process. |
| `AVN_WARN_WAL_MB` | `1024` | Show a database warning when a game's current WAL exceeds this many MiB |
| `AVN_WARN_DISK_PERCENT` | `15` | Show a server warning when disk space available on the data volume falls below this percentage |
| `AVN_WARN_LAG_MINUTES` | `30` | Show a database warning when an enabled summary's estimated backlog exceeds this many minutes at the daily check |
| `AVN_ANALYTICS_WORKER_DEFAULT_ENABLED` | `true` | Initial processing choice only; the stored administrator Start/Stop choice wins on all later starts. Pass the same setting to all services |
| `AVN_ANALYTICS_BATCH_ROWS` | `5000` | Historical events copied per worker transaction (100–100000) |
| `AVN_SCAN_PROCESSES` | `1` | Processes a big Levels or Players read is spread over. Each player is worked out separately, so with 4 cores `4` makes a big game's pages several times faster with the same answers. `1` uses no extra processes. Give the admin container the CPU and memory for it (about 300 MB per process) |
| `AVN_SQLITE_CACHE_MB` | `32` | SQLite page cache per connection, in MiB, for the game file and again for a page's temporary tables (beyond it they spill to `SQLITE_TMPDIR`). Allocated only as used. Raise it on a slow disk when there is memory to spare |
| `AVN_SQLITE_MMAP_MB` | `256` | How much of a game's database is read memory-mapped, in MiB: reads share the operating system's file cache instead of copying pages into each connection. `0` turns it off |
| `AVN_ACTIVITY_ROLLUP` | `true` | Overview, the filter menus, Events, the Games list and Players count from per-hour activity rows (one per session, hour and event name, kept beside the facts) instead of every event, when that gives the same answer: whole-hour ranges and time zones, no player segment. Players also takes each whole session's length and status from a per-session row (sessions crossing the range edges, only partly kept by the filters or with newer events are worked out from their events); searches, player conditions and metrics read every event. About 4-9x faster on a 250k-event game. `false` counts every event as before |
| `AVN_LEVEL_ROLLUP` | `true` | Levels and its player groups read kept attempt blocks with newly arrived events in the same snapshot. Dictionary mappings and test-environment rules apply when reading (after a dictionary edit the page reads the original events until the worker has re-interpreted them). Over 60 days of a 1M-event synthetic game the Levels table and features were about 7-15x faster, a level's player list about 2-3x. Kept reads have no event cap, so the "too many events in this range" warning only appears on the original path (also used while the kept rows are far behind). `false` only switches off these reads: the worker still builds and keeps the rows |
| `AVN_EVENT_STATS_ROLLUP` | `true` | Use kept all-time event and parameter totals for Events, Event setup, Discovery and dictionary import. `false` counts from the events live |
| `AVN_EVENT_DAY_ROLLUP` | `true` | Ads, Economy, Store, Onboarding, Performance, Stability and `count_events` read kept per-player-day event rows (one per event name, UTC day, player, version, build, platform, country, reported environment and the few parameters those pages group by, with the sums they add up) instead of every event of the range, when that gives the same answer: a range with at least one whole UTC day. The partial days at the ends and newer events are read live. `false` reads every event |
| `AVN_PLAYER_ROLLUP` | `true` | Retention, churn risk, Acquisition and LTV, Who stays, Ad impact, the install-source segments and the Players chips read kept per-player and per-player-day rows (`player_summary`, `player_days`, `player_values`, built by the analytics worker beside the facts) plus the newer facts live, instead of every player's whole history. `false` reads the events as before |
| `AVN_MAX_SCAN_EVENTS` | `5000000` | Most events one Levels or funnel read may go through. Levels reads each active player's whole history, so a game with millions of events refuses Levels ("Too much player history") until this is raised |
| `AVN_MAX_BODY_BYTES` | `1048576` | Largest accepted request body |
| `AVN_HOST_DATA_DIR` | `./data` | Host folder holding all data |
| `AVN_UID` / `AVN_GID` | `1000` | User that owns the data folder |
| `SQLITE_TMPDIR` | `/data/sqlite-tmp` in Compose; otherwise `<AVN_DATA_DIR>/sqlite-tmp` through the container entrypoint | Disk-backed SQLite query scratch directory inside the container; created and write-checked before startup. A custom location needs a writable disk mount. Outside Docker, create the directory and set this standard SQLite variable before launching Python. |
| `AVN_BIND_HOST` | `127.0.0.1` | Address the ports bind to (`0.0.0.0` = all interfaces) |
| `AVN_INGEST_PORT` / `AVN_ADMIN_PORT` | `8100` / `8101` | Host ports |
| `AVN_MAX_EXPORT_BYTES` | `268435456` | Largest raw export |
| `AVN_MCP` | `true` | Serve the read-only MCP server at `/mcp` (see [Read-only MCP server](#read-only-mcp-server)) |
| `AVN_PUBLIC_MCP_URL` | none | Public address of this service, shown with each MCP key (for example `https://analytics.example.com`) |
| `AVN_MCP_CALLS_PER_MINUTE` | `60` | Calls one MCP key may make per minute |
| `AVN_MCP_CONCURRENT_QUERIES` | `1` | Simultaneous external MCP game queries per admin process, shared across keys. Excess queries get a busy response |
| `AVN_COST_API_URL` | none | Campaign cost endpoint for the Acquisition page (see [Ads and Acquisition](#ads-and-acquisition)); empty leaves cost out |
| `AVN_PUBLIC_INGEST_URL` | none | Public collection address shown on the Game settings page |
| `AVN_ACCESS_TEAM_DOMAIN` / `AVN_ACCESS_AUDIENCE` | none | Cloudflare Access team domain and application audience tag; set both to turn on [team access](#team-access-and-workspaces) |
| `AVN_ADMIN_EMAIL` | none | Always an admin; the person named on the "no access" page |
| `AVN_LAN_ADMIN` | `true` | Requests from your own network (not through Cloudflare) count as admin |
| `AVN_NUTBOT*` | see `.env.example` | NutBot assistant: on/off (`AVN_NUTBOT`, default on), default agent, default and cheap model per agent, daily limit, run time, chat retention (`AVN_NUTBOT_KEEP_DAYS`), allowance warning (`AVN_NUTBOT_LIMIT_WARN`), adapter paths |
| `AVN_NUTBOT_HIDE_MODELS` | empty | Comma-separated model names never offered or run, any case; `*` matches anything (e.g. `*fable*,opus`). NutBot already lists only the models each agent reports |

## Storage layout

```text
data/
  registry.sqlite3       games, API keys, rate-limit counters, workspaces, team, game access, activity log, NutBot chats and usage
  games/<uuid>.sqlite3   raw events, dictionary (with unconfirmed AI drafts and import history), session environments, environment fixes and saved funnels for one game
                         plus derived analytics tables (analytics_*: per-event facts and their progress), rebuilt from the raw events, never the other way round
  icons/<uuid>.png       game icons
  exports/               temporary downloads
  sqlite-tmp/            SQLite query scratch files (container startup creates this directory)
  deleted/               games and icons you deleted (not erased)
  nutbot/                NutBot's agent sign-ins and the agents' own transcripts (only if NutBot is used)
```

Raw events are kept indefinitely; there is no retention job or deletion endpoint yet, so watch your disk space. The analytics facts add about half again to a game's database (54% on the synthetic benchmark games, see `docs/analytics-pipeline.md`). To move or back up the data, stop both services and copy the **whole** directory (SQLite may hold committed data in `-wal` sidecar files). Keep the data on a local filesystem, not SMB or NFS. Clients simply queue events during the downtime.

SQLite sorting, grouping and distinct counts can spill to temporary files. The container entrypoint
sets `SQLITE_TMPDIR` on the writable data mount, so these queries use disk capacity instead of the
small `/tmp` RAM disk. Both services use this startup path, including after container recreation.
SQLite manages its query scratch files automatically; no scheduled cleanup or dashboard clean
button is needed. Keep free space on the data disk. Do not delete live SQLite files or WAL sidecars.

## Public exposure (Cloudflare Tunnel example)

Any reverse proxy or tunnel works if it forwards only `POST /v1/events` to the ingest port and answers 404 to everything else; example configs for Cloudflare Tunnel, Caddy and nginx are in [`DEPLOYMENT.md`](DEPLOYMENT.md). When using Cloudflare, country detection reads the `CF-IPCountry` header, which Cloudflare adds and a reverse proxy such as Caddy forwards by default. Verify that the header reaches the ingest service in your setup. Without it, `country` is stored as `null`. See [`DEPLOYMENT.md`](DEPLOYMENT.md) for a full self-hosting guide.

## Development

Python 3.12+, Node 20+ (for the website) and a SQLite build with the WAL-reset fix (3.51.3+, or the 3.44.6 / 3.50.7 backports); the Docker image compiles a pinned version.

```bash
scripts/setup.sh      # .venv + Python deps, npm ci in web/
scripts/check.sh      # website typecheck, tests and build; ruff; pytest
scripts/dev.sh        # the admin website on http://127.0.0.1:8201 with a throwaway ./data
cd web && npm run dev # live reload on http://127.0.0.1:5190 while editing the website
```

The website lives in `web/`: React + TypeScript + Vite on [AVN Style](https://github.com/Zohaib2244/AVN-Style)'s `@avn/ui` components (the `avn-ux` rules with the `avn-family` look), TanStack Query and Router, Motion. `npm run build` writes it to `avn_analytics/static/`, which FastAPI serves; the Dockerfile does this in a Node stage, so a deployment needs no Node on the server.

The tests cover duplicate retries, concurrent writes, game isolation, key deletion, validation and limits, funnels, players, stories and journeys, levels and the players behind them, retention and time zones, DAU, environment filters and fixes, filtered exports, workspaces and roles, NutBot's tools, rate limiting across instances, export periods and timezones, storage failures, dictionary output, country handling and data-directory relocation. The website's own tests (Vitest) cover the request contract, the filter and condition models, the timeline, levels and funnel maths and the dialogs; `tests/test_conditions.py` runs the browser's condition matcher and the server's SQL over the same events.

For an owner-run release and deployment on a configured server, use
`scripts/deploy.sh --release` (optionally followed by `minor`, `major` or an explicit tag).
It runs the checks, then asks once before tagging, pushing and deploying that exact release.
If main is already tagged, it only confirms deployment of that tag. Direct
`scripts/deploy.sh` and `scripts/deploy.sh --rollback` each keep their own confirmation;
`--yes` explicitly skips confirmation for scripted use. Health checks and automatic rollback
still run. The T3 **Deploy** action uses the combined command.

## Roadmap

- A data-retention policy and a backup schedule.
- Archiving of old raw events.
- A faster index for very large games.
- Tuning rate limits from real device counts, plus load and power-loss testing.
