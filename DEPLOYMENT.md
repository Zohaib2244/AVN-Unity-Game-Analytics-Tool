# Self-hosting guide

How to run AVN Analytics on your own machine: a home server, a mini PC, a Raspberry Pi class
board or a small VPS. Allow about 15 minutes, plus extra for exposing it to the internet.

You run two services from one image, sharing one data directory:

| Service | Port | Who may reach it |
| --- | --- | --- |
| **Ingest**: receives event batches from games | `8100` | The public internet, through a proxy or tunnel. Only `POST /v1/events`. |
| **Admin**: management website, admin API, exports | `8101` | You only (localhost, an SSH forward or a VPN). Never publish it. |

## 1. Requirements

- Linux (any distro) with **Docker Engine and the Compose plugin**.
- About 1 GB RAM free and local disk space (an event is roughly 0.5 KB on disk). Use a local filesystem, not NFS or SMB.
- A way to reach the ingest service from the internet if your games are not on your LAN: a domain name plus a Cloudflare Tunnel, or a reverse proxy with TLS (section 4).

No Docker? See [Running without Docker](#running-without-docker).

## 2. Install

```bash
git clone <this repository> avn-analytics && cd avn-analytics

cp .env.example .env
mkdir -p data && chmod 700 data

python3 -c 'import secrets; print(secrets.token_urlsafe(48))'   # copy this output
id -u; id -g                                                    # note both numbers
```

Edit `.env`:

| Variable | What to set |
| --- | --- |
| `AVN_ADMIN_TOKEN` | The random token you just generated (32+ characters). The admin service refuses to start without it. |
| `AVN_UID` / `AVN_GID` | The numbers from `id -u` / `id -g`, so the containers can write `data/`. |
| `AVN_HOST_DATA_DIR` | Where data lives. `./data` is fine; an absolute path also works if you create it first and the UID can write to it. |
| `SQLITE_TMPDIR` | SQLite query scratch directory **inside** the containers. Defaults to `/data/sqlite-tmp` on the disk-backed data mount; startup creates and write-checks it. If changed, mount a writable local disk at that location too. |
| `AVN_REQUESTS_PER_MINUTE` | Per-API-key rate limit. Default 120; raise it if many players share one key. |
| `AVN_READ_CACHE_SECONDS` | How long the dashboard reuses a slow answer. Default 60; `0` turns it off. New events appear once it has passed. |
| `AVN_READ_DEADLINE_SECONDS` | Time limit for dashboard reads and MCP/NutBot tool calls. Default 120 seconds. Set `0` to disable the per-read deadline. NutBot tools also stop when the answer ends. |
| `AVN_WAL_CHECKPOINT_SECONDS` / `AVN_WAL_CHECKPOINT_MB` / `AVN_WORKER_REST_MS` | The worker attempts a checkpoint every 300 seconds or when a write-ahead log (`-wal`) exceeds 256 MiB. It rests 100 ms after each piece of work so readers have time to finish. |
| `AVN_WORKER_SNAPSHOT_SECONDS` | Caps individual worker read snapshots. Default 30 seconds. |
| `AVN_LONG_READ_SECONDS` | Logs each database connection open longer than this once, with its route, tool name or opening stack. It measures how long the connection has been open, not how long a read transaction lasted. Default 60 seconds. `0` turns it off. |
| `AVN_ANALYTICS_READ_MODE` | `facts` (default) reads checked facts and falls back to raw events for incomplete games. `legacy` always uses raw events. Set `AVN_ANALYTICS_READ_MODE=facts` in `.env` before deploying this release if you used `prepared`. A leftover `prepared` setting uses `facts` and logs one warning per process. |
| `AVN_BIND_HOST` | Address the ports bind to. Default `127.0.0.1` (this machine only); use `0.0.0.0` to listen on all interfaces, for example when a proxy on another host forwards to it. |
| `AVN_INGEST_PORT` / `AVN_ADMIN_PORT` | Host ports. Defaults 8100 and 8101. |
| `AVN_MAX_EXPORT_BYTES` | Largest raw export. Default 256 MiB. |

Keep the token out of game builds and source control, then start:

```bash
chmod 600 .env
docker compose up -d --build --wait
docker compose ps
curl --fail http://127.0.0.1:8100/healthz        # {"status":"ok",...}
```

The first build compiles a pinned SQLite (the server refuses SQLite versions with a known WAL-reset corruption bug), so it takes a few minutes. By default both ports bind to `127.0.0.1` only (`AVN_BIND_HOST`), so nothing is exposed yet.

## 3. First use

1. Open **`http://127.0.0.1:8101`** on that machine (or from your workstation: `ssh -N -L 8101:127.0.0.1:8101 you@your-server`, then open the same address locally).
2. There is no sign-in page: the admin site has no login of its own, and (with the defaults) every request that reaches it is an admin. That is why the port stays private and the guide uses an SSH forward; to let other people in, put Cloudflare Access in front of it (see [Team access](#team-access)). The `.env` token is for scripts.
3. **Games, Register a game**: enter a name, bundle ID (`com.example.mygame`) and platform (`android`, `ios`...). Register iOS and Android separately if you want separate databases.
4. Copy the **API key**. It is shown once; you can issue more later (rotate by creating a new key, shipping it, then revoking the old one).
5. Optionally describe your events on the **Event dictionary** page, and, if your game names its session and level events differently, map them under **Event setup**. The descriptions end up in every export.

Send a test event from the server itself:

```bash
curl --fail-with-body http://127.0.0.1:8100/v1/events \
  -H "X-API-Key: YOUR_GAME_KEY" -H 'Content-Type: application/json' \
  -d '{"events":[{"event_id":"5ef8a227-1206-4715-b46a-79521b21494e","name":"test_event",
       "params":{"n":1},"device_id":"test-device","session_id":"s1","app_version":"1",
       "build":"1","platform":"android","client_ts":"2026-01-01T00:00:00Z"}]}'
# {"accepted":1,"duplicates":0,"server_ts":"..."}   (run it again: accepted 0, duplicates 1)
```

## 4. Let your games reach it

Games only ever call `POST https://your-domain/v1/events`. Whatever you choose must:

- terminate **HTTPS** (mobile platforms require it),
- forward **only** `POST /v1/events` to `127.0.0.1:8100`, answering 404 to everything else,
- never route anything to port `8101`.

### Option A: Cloudflare Tunnel (no open ports at home)

Good for home servers behind NAT. You need a domain on Cloudflare and `cloudflared` installed.

**Dashboard-managed tunnel:** in Cloudflare Zero Trust, *Networks, Tunnels*, add a **Public Hostname** to your tunnel: subdomain/domain such as `analytics.example.com`, type `HTTP`, URL `127.0.0.1:8100` (or the address of whatever proxy sits in front, see option B). A dashboard hostname forwards every path, so to keep other paths closed also put a proxy in front (option B), or add a Cloudflare WAF rule that blocks anything except `POST /v1/events`.

**Config-file tunnel:** a `config.yml` that routes only `/v1/events` to port 8100 and ends with a 404 catch-all:

```yaml
tunnel: YOUR_TUNNEL_ID
credentials-file: /etc/cloudflared/YOUR_TUNNEL_ID.json

ingress:
  - hostname: analytics.example.com
    path: ^/v1/events$
    service: http://127.0.0.1:8100
  - service: http_status:404
```

Check it with `cloudflared tunnel ingress validate`.

If `cloudflared` runs in a container, `127.0.0.1` is the container itself; use host networking or a shared Docker network instead.

### Option B: Reverse proxy with TLS

**Caddy** (gets certificates automatically):

```caddyfile
analytics.example.com {
    @ingest {
        method POST
        path /v1/events
    }
    handle @ingest {
        reverse_proxy 127.0.0.1:8100
    }
    handle {
        respond 404
    }
}
```

**nginx** (add your own TLS config or certbot):

```nginx
server {
    listen 443 ssl;
    server_name analytics.example.com;
    # ssl_certificate ... ssl_certificate_key ...

    client_max_body_size 1m;

    location = /v1/events {
        limit_except POST { deny all; }
        proxy_pass http://127.0.0.1:8100;
    }
    location / { return 404; }
}
```

If your proxy runs **in Docker**, join it to the ingest service's network instead of using `127.0.0.1`: `docker compose -f compose.yaml -f compose.proxy.example.yaml up -d` (edit the network name in that file) and proxy to `http://avn-analytics-ingest:8000`.

### Verify it

```bash
curl -i -X POST https://analytics.example.com/v1/events            # 401: reachable, key missing
curl -i https://analytics.example.com/                            # 404: nothing else exposed
curl -i https://analytics.example.com/openapi.json                # 404
```

### Edge rate limiting

The app rate-limits per API key, but the key ships in your game, so junk traffic with bad keys still reaches your server. Add a rate-limit rule at your edge (Cloudflare WAF rate limiting, or `limit_req` in nginx) for `/v1/events`.

### Country data

The server fills each event's `country` from the `CF-IPCountry` header, which Cloudflare adds to proxied requests. Reverse proxies such as Caddy and nginx pass it through. Without Cloudflare in front, `country` is `null`. The header is trusted as-is, so only expose the ingest service through your proxy and not directly.

## 5. Connect the Unity SDK

Import `AVNAnalytics.unitypackage` (download it from the website under **Settings → Unity SDK**) into your project. Enter your endpoint and key on `Assets/AVNAnalytics/Resources/AVNGameAnalyticsConfig.asset`, then call `AVNGameAnalytics.Initialize();` once at startup. Confirm arrival on the website's Overview or Games page.

## 6. Exports

Open a game, then its **Exports** page. Choose the days (up to 366), optional filters (environment, app version, build, country, platform; editor and development data is hidden by default) and a time basis (`server_ts` = arrival, `client_ts` = when it happened). You get a ZIP with `events.parquet`, `events.jsonl.gz`, `events.md` (the data dictionary), `ANALYSIS.md` (a guide for AI assistants) and `manifest.json`. Scripted version:

```bash
set -a; . ./.env; set +a
curl -H "Authorization: Bearer $AVN_ADMIN_TOKEN" -o export.zip \
  "http://127.0.0.1:8101/v1/games/$GAME_ID/export?date=2026-10-04&period=week&basis=client_ts&not_env=editor"
```

Hand the ZIP to an AI agent or load it into DuckDB, pandas or a dashboard tool.

### Dashboards

You don't need an export to look at your data: each game has **Overview** (with daily active users), **Retention**, **Funnels**, **Levels** and **Players** pages on the website, plus the optional [NutBot](README.md#nutbot) assistant, computed live from the event database. See the [README](README.md#dashboards) for what each shows, how environments are decided, and the limits (very large ranges and millions of events can take a few seconds).

When you upgrade from a version without dashboards, nothing needs migrating by hand: on first start the server adds the new per-game tables (session environments, saved funnels and environment fixes) and fills the environments from existing `session_start` events. Back up `data/` first, as always.

## Team access

Skip this if you are the only user. To let a team in, with workspaces and roles (see the [README](README.md#team-access-and-workspaces)):

1. **Cloudflare Access:** in Zero Trust → Access → Applications, edit the application that protects the admin hostname and add an Allow policy for the people who should reach the site (their emails, or *Emails ending in* a company domain). Leave the separate Bypass application for `POST /v1/events` as it is, so games can still send events. Cloudflare only decides who reaches the site; the app's Team page decides what they can do.
2. **Find two values:** the team domain (Zero Trust → Settings → Custom pages, shown as `<team>.cloudflareaccess.com`) and the application's **Application Audience (AUD) Tag** (on the application's page under Access controls → Applications; the tab it lives on varies between dashboard versions, so look for the label).
3. **Set them in `.env`:**

   ```bash
   AVN_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com
   AVN_ACCESS_AUDIENCE=<the AUD tag>
   AVN_ADMIN_EMAIL=you@yourcompany.com     # the email you sign in with; always an admin
   AVN_LAN_ADMIN=true
   ```

4. **Restart the admin service:** `docker compose up -d admin`. Open the site through Cloudflare, sign in, then use **Workspaces** and **Team** to set up who can do what. Anyone who passes Cloudflare without being listed sees a page telling them to contact `AVN_ADMIN_EMAIL`.

The team domain and audience tag let the server verify Cloudflare's signed sign-in token, so nobody can pretend to be someone else. If something is misconfigured and you can't sign in remotely, you are not locked out: open the site from your own network (it counts as the admin), or call the API with the admin token. Remove the `AVN_ACCESS_*` values to return to single-user mode. Your reverse proxy must forward the `Cf-Access-Jwt-Assertion` header (Caddy and nginx do by default) and should set `X-Forwarded-For` (Caddy does), because the server uses it to tell a request from your home network from one that came through Cloudflare.

**Upgrading from a version without workspaces:** nothing to do by hand. On first start the server creates a "Default" workspace, puts every game and person in it, and keeps their roles. Back up `data/` first, as always.

## 7. Operating it

```bash
docker compose ps                          # status and health
docker compose logs --tail 100 -f          # logs
docker compose stop                        # stop (data is untouched)
docker compose up -d --wait                # start
```

- **Updating:** `git pull`, then `docker compose up -d --build --wait`. The ingest and admin services both use the image, so rebuild both: a brief restart of ingest is safe (games queue events and retry). Keep `.env` and `data/` as they are. Do not overwrite `.env` with `.env.example` or you will lose the admin token.
- **Updating past November 2026 (slimmer stored events, kept totals):** nothing is rebuilt at startup. The worker fills the new all-time totals in the background (Settings → Analytics processing must be running). Events stored from then on keep their ID, name and times only as columns, so an older version rolled back to cannot export them; roll forward instead. To shrink events stored earlier, run `docker compose exec -T admin python -m avn_analytics.storage_report --game <id> --slim --compact --yes` per game at a quiet time (see [load times and size](docs/load-time-and-size.md)).
- **Boot:** services use `restart: unless-stopped`; enable the Docker service at boot (`systemctl enable docker`).
- **Rotating the admin token:** edit `AVN_ADMIN_TOKEN` in `.env`, then `docker compose up -d --force-recreate`.
- **Disk:** check free space occasionally. There is no automatic retention or deletion, and a full disk makes the server return 503 (clients keep their events and retry), so plan capacity or export and archive.
- **SQLite temporary space:** both services send query scratch files to `/data/sqlite-tmp`, using the data disk's free space. `/tmp` remains a small RAM disk for other tools. Increasing `/tmp` is only a workaround for older images: tmpfs consumes container memory and can fill again as queries grow. The image entrypoint creates the scratch directory as the runtime UID and refuses startup if it cannot create and write a file there. SQLite removes query scratch files itself; do not clean active files manually.
- **Failures are safe:** if the server is down, games queue events on the device and catch up later.

## 8. Backups and moving to another disk

All state lives in `data/`:

```text
data/
  registry.sqlite3       games, keys, rate limits, workspaces, team, game access, activity log
  games/<uuid>.sqlite3   one database per game
  icons/                 game icons
  deleted/               deleted games and icons (moved here, not erased)
  nutbot/                NutBot's agent sign-ins and the agents' own transcripts (if used)
  exports/               temporary download files (safe to delete when stopped)
  sqlite-tmp/            SQLite query scratch space (normally empty between queries)
```

SQLite runs in WAL mode, so a live `.sqlite3` file can be missing committed data that is still in its `-wal` sidecar. **Stop both services** before copying, and copy the whole directory:

```bash
docker compose stop
rsync -a ./data/ /mnt/backup/avn-analytics/
docker compose up -d --wait
```

To move to a new disk: stop, `rsync -a ./data/ /new/disk/avn-data/`, set `AVN_HOST_DATA_DIR=/new/disk/avn-data` in `.env`, run `docker compose up -d --force-recreate`, and compare event counts on the website before deleting the old copy. Keep backups on a different physical device and test a restore now and then. A copy on the same disk does not protect you from disk failure.

## 9. Security checklist

- [ ] Only `POST /v1/events` is reachable from the internet; port 8101 is not routed anywhere public.
- [ ] HTTPS is enforced at your proxy or tunnel.
- [ ] `.env` is `chmod 600`, and the admin token is not in any game build or repository.
- [ ] Remember the dashboard stores each new API key's full value (so it can be copied again): keep port 8101 and `data/` private, and back them up as sensitive.
- [ ] Remote admin access goes through SSH forwarding, a VPN or Cloudflare Access: the website has no login of its own, so nothing else should reach port 8101.
- [ ] Edge rate limiting is on for the ingest hostname.
- [ ] Backups run and have been restored at least once.
- [ ] Your store privacy disclosures cover the device, user and (IP-derived) country data you collect.

## 10. Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `docker compose up` complains about `AVN_ADMIN_TOKEN` | It is empty in `.env`. |
| Ingest or admin container restarts, log says "Use SQLite 3.51.3+" | You are running outside the Docker image on an older system SQLite. Use the image. |
| Permission errors writing `data/` | `AVN_UID`/`AVN_GID` don't match the owner of the data directory. |
| Game gets **401** | Wrong, deleted or missing API key, or the proxy strips the `X-API-Key` header. |
| Game gets **404/405** | Proxy only allows `POST /v1/events`; check the URL path and method. |
| Game gets **415** | A `Content-Encoding` other than gzip (for example a proxy re-encoding the body). An SDK talking to a server that predates gzip support falls back to plain JSON by itself. |
| Game gets **429** | Per-key rate limit; the SDK backs off. Raise `AVN_REQUESTS_PER_MINUTE` if many players share a key. |
| **503** responses | Database or disk problem; check the SQLite error in container logs. `SQLITE_FULL` can mean a full query-temp filesystem even when the main disk has space. Current images set `SQLITE_TMPDIR=/data/sqlite-tmp`; check the effective container environment and free space on that mount. Older images may still spill to the small `/tmp` tmpfs. |
| Container exits with "SQLite temporary storage is unavailable" | The configured `SQLITE_TMPDIR` cannot be created or written by the container UID, or its disk is full. Correct the mount, ownership or capacity before restarting. |
| Events never show up, SDK says "offline" | Device has no connectivity, or the endpoint URL in the SDK config is wrong (check `AVNGameAnalytics.LastStatus`). |
| `country` is always `null` | Not behind Cloudflare, or a proxy drops the `CF-IPCountry` header. |
| Admin hangs: **503** "Exceeded concurrency limit", `unhealthy`, almost no CPU | Requests are stuck waiting on something. **Before restarting**, run `docker compose kill -s USR1 admin`, then `docker compose logs --tail 400 admin`: it prints every thread's stack (what each request is waiting on) and keeps running. Save that output, then restart. |

## Running without Docker

Needs Python 3.12+, Node 20+ (only to build the website once) and a patched SQLite (3.51.3+, or the 3.44.6 / 3.50.7 backports). Check with `python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'`; if it is too old, use the Docker image.

```bash
(cd web && npm ci && npm run build)      # writes the website to avn_analytics/static/
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock && .venv/bin/pip install -e .
export AVN_DATA_DIR=/var/lib/avn-analytics AVN_ADMIN_TOKEN='your-long-random-token'
.venv/bin/uvicorn avn_analytics.api:create_ingest_app --factory --host 127.0.0.1 --port 8100
.venv/bin/uvicorn avn_analytics.api:create_admin_app --factory --host 127.0.0.1 --port 8101 --workers 1
```

Run each as a systemd service (one `ExecStart=` line per unit, `Restart=on-failure`, a dedicated user that owns the data directory) so they survive reboots. Keep the admin service at **one worker** so the one-export-at-a-time limit stays effective.

### Analytics worker

The `worker` Compose service has its own 512 MB memory and 0.5 CPU limit. It shares the
data mount, but has no Docker socket or published port. Global administrators use
Settings → Analytics processing to request Start or Stop; the container stays running
to acknowledge controls. Events continue to be collected while processing is stopped.
An absent heartbeat is shown as Unavailable, never as an acknowledged Stop.

Set `AVN_ANALYTICS_WORKER_DEFAULT_ENABLED` consistently on all services: it initializes
the choice once, and cannot override a stored Stop. `AVN_ANALYTICS_BATCH_ROWS` bounds
backfill transactions.
See the README Configuration table for defaults and valid ranges.

#### Staged rollout and rollback

1. Stop the application services and use the existing whole-data-directory backup procedure,
   including SQLite sidecars. Restore that backup to an isolated location and verify it before
   proceeding. Do not copy individual open `.sqlite3` files or remove WAL files.
2. Start the new version with `AVN_ANALYTICS_READ_MODE=legacy`. Schema installation is additive;
   historical facts backfill runs in the worker, never in API startup. Use Settings to Stop
   processing if catch-up needs to wait; event ingestion remains available.
3. Check `python -m avn_analytics.analytics status` inside the worker. Facts must be ready and
   checked before relying on their read path. `prepare --dry-run` reports without backfilling.
4. Select `facts` reads and restart admin.
5. Exercise Stop while work is active, ingest synthetic events, restart with Off still stored,
   Start, and check that it catches up. Observe errors, pending work and the last successful update.

The worker invalidates prepared answers and removes their tables in short transactions
when a game has caught up. The session-change log and its triggers remain for rollback.
SQLite can reuse the freed pages. Raw events and facts are retained.

On a problem, request Stop and switch admin to `legacy`. Retain the raw data,
additive schema and sidecars; do not run a destructive down migration or restore an old backup over
newly accepted events. The additive triggers continue to populate facts when a compatible older
binary inserts raw events. Release and live deployment commands remain owner operations.

## Deploy from a development checkout over SSH

Configure an OpenSSH host alias on the development machine with the production
hostname, user, port and identity. Verify its host key on first connection.
The SSH account needs Docker Compose access and write access to the deployment
checkout. Its checkout must be able to fetch release tags from its own origin.

Save the SSH destination for this checkout with `git config --local avn.deploySSH my-deploy-alias`. You can also override it by exporting `AVN_DEPLOY_SSH` in the shell that runs the deploy action. If necessary
also export `AVN_DEPLOY_REMOTE_ROOT`, the directory containing the production
`avn-analytics/src` checkout and `avn-analytics/config` directory. These are
deployment shell settings. Putting them in the Compose env file alone has no effect.

Deploys can send a push alert (deployed, failed and rolled back, or down) to an
[ntfy](https://ntfy.sh) topic. It is off until you set it for this checkout:
`git config --local avn.ntfyUrl https://ntfy.example/releases`, plus
`git config --local avn.ntfyTokenFile ~/path/to/token` if the topic needs a token.
Alerts are sent from the machine that runs the script, so SSH deploys need no
settings on the server. `AVN_NOTIFY=0` turns them off for one run.
`scripts/release.sh` also creates a GitHub release page listing the commits when
`gh` is installed and logged in (`AVN_RELEASE_PAGE=0` skips it).

From a clean development checkout on main:

```bash
scripts/deploy.sh --status
scripts/deploy.sh --release
```

The combined command checks the remote installation, runs the release checks
locally, asks for confirmation, publishes the version, and deploys that exact
tag over SSH. The existing host configuration supplies the production volumes
and services. Use `scripts/deploy.sh vX.Y.Z` to retry a published release and
`scripts/deploy.sh --rollback` to restore the previous release.
