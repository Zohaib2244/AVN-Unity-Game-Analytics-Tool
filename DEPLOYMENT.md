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
| `AVN_REQUESTS_PER_MINUTE` | Per-API-key rate limit. Default 120; raise it if many players share one key. |
| `AVN_READ_CACHE_SECONDS` | How long the dashboard reuses a slow answer. Default 60; `0` turns it off. New events appear once it has passed. |
| `AVN_LEVEL_PLAN_SECONDS` | How long the Levels chart reuses how it groups a very long game's rarely reached levels. Default 1800; `0` turns it off. Counts stay exact; only where the ranges start can lag behind new events. |
| `AVN_READ_DEADLINE_SECONDS` | Time limit for dashboard reads and MCP/NutBot tool calls. Default 120 seconds. Set `0` to disable the per-read deadline. NutBot tools also stop when the answer ends. |
| `AVN_WAL_CHECKPOINT_SECONDS` / `AVN_WAL_CHECKPOINT_MB` / `AVN_WORKER_REST_MS` | The worker attempts a checkpoint every 300 seconds or when a write-ahead log (`-wal`) exceeds 256 MiB. It rests 100 ms after each piece of work so readers have time to finish. |
| `AVN_WORKER_SNAPSHOT_SECONDS` | Caps individual worker read snapshots. Default 30 seconds. |
| `AVN_LONG_READ_SECONDS` | Logs each database connection open longer than this once, with its route, tool name or opening stack. It measures how long the connection has been open, not how long a read transaction lasted. Default 60 seconds. `0` turns it off. |
| `AVN_BIND_HOST` | Address the ports bind to. Default `127.0.0.1` (this machine only); use `0.0.0.0` to listen on all interfaces, for example when a proxy on another host forwards to it. |
| `AVN_INGEST_PORT` / `AVN_ADMIN_PORT` | Host ports. Defaults 8100 and 8101. |
| `AVN_CLICKHOUSE_PASSWORD` / `AVN_CLICKHOUSE_READ_PASSWORD` | Required, distinct strong passwords for the bundled writer and read-only users. |
| `AVN_CLICKHOUSE_URL` | Required outside Compose; Compose uses `http://clickhouse:8123`. |
| `AVN_MAX_EXPORT_BYTES` | Largest raw export. Default 256 MiB. |

Keep the token out of game builds and source control, then start:

```bash
chmod 600 .env
docker compose up -d --build --wait
docker compose ps
curl --fail http://127.0.0.1:8100/healthz        # {"status":"ok",...}
```

The first build installs the app and builds the website; Compose starts the pinned ClickHouse service automatically. By default both ports bind to `127.0.0.1` only (`AVN_BIND_HOST`), so nothing is exposed yet.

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

Games call `POST https://your-domain/v1/events` and, when they use [Remote Config](docs/remote-config.md), `POST https://your-domain/v1/config`. Whatever you choose must:

- terminate **HTTPS** (mobile platforms require it),
- forward **only** `POST /v1/events` and `POST /v1/config` to `127.0.0.1:8100`, answering 404 to everything else,
- never route anything to port `8101`.

If you use the editor plugin's connect button or send [release notes](docs/history.md) from builds, also forward `POST /v1/provision` and `POST /v1/releases` to the same port. The configs below leave them out.

### Option A: Cloudflare Tunnel (no open ports at home)

Good for home servers behind NAT. You need a domain on Cloudflare and `cloudflared` installed.

**Dashboard-managed tunnel:** in Cloudflare Zero Trust, *Networks, Tunnels*, add a **Public Hostname** to your tunnel: subdomain/domain such as `analytics.example.com`, type `HTTP`, URL `127.0.0.1:8100` (or the address of whatever proxy sits in front, see option B). A dashboard hostname forwards every path, so to keep other paths closed also put a proxy in front (option B), or add a Cloudflare WAF rule that blocks anything except `POST /v1/events` and `POST /v1/config`.

**Config-file tunnel:** a `config.yml` that routes only `/v1/events` and `/v1/config` to port 8100 and ends with a 404 catch-all:

```yaml
tunnel: YOUR_TUNNEL_ID
credentials-file: /etc/cloudflared/YOUR_TUNNEL_ID.json

ingress:
  - hostname: analytics.example.com
    path: ^/v1/(events|config)$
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
        path /v1/events /v1/config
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
    location = /v1/config {  # only for Remote Config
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

1. **Cloudflare Access:** in Zero Trust → Access → Applications, edit the application that protects the admin hostname and add an Allow policy for the people who should reach the site (their emails, or *Emails ending in* a company domain). Leave the separate Bypass application for `POST /v1/events` (and `/v1/config`, if games use Remote Config) as it is, so games can still reach it. A missing bypass shows as games getting Cloudflare's sign-in page instead of an answer. Cloudflare only decides who reaches the site; the app's Team page decides what they can do.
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

- **Updating:** Follow the [0.2.1 upgrade](#upgrading-from-020-to-021) first if `events` still uses the 0.2.0 partition layout. For routine updates, use `git pull`, then `docker compose up -d --build --wait`. Ingest and admin share the image. A brief restart of ingest is safe because games queue events and retry. Keep `.env` and `data/` as they are. Do not overwrite `.env` with `.env.example` or you will lose the admin token.
- **Boot:** services use `restart: unless-stopped`; enable the Docker service at boot (`systemctl enable docker`).
- **Rotating the admin token:** edit `AVN_ADMIN_TOKEN` in `.env`, then `docker compose up -d --force-recreate`.
- **Disk:** check free space occasionally. There is no automatic retention or deletion, and a full disk makes the server return 503 (clients keep their events and retry), so plan capacity or export and archive.
- **Failures are safe:** if the server is down, games queue events on the device and catch up later.

## 8. Backups and moving to another disk

All state lives in `data/`:

```text
data/
  clickhouse/           ClickHouse database files (all events and app records)
  icons/                game icons
  nutbot/               agent sign-ins and transcripts
  exports/              temporary downloads
```

Stop all services, including ClickHouse, before copying the whole directory:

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
| Permission errors writing `data/` | `AVN_UID`/`AVN_GID` don't match the owner of the data directory. |
| Game gets **401** | Wrong, deleted or missing API key, or the proxy strips the `X-API-Key` header. |
| Game gets **404/405** | The proxy only allows `POST /v1/events` and `POST /v1/config`; check the URL path and method. |
| Game gets **415** | A `Content-Encoding` other than gzip (for example a proxy re-encoding the body). An SDK talking to a server that predates gzip support falls back to plain JSON by itself. |
| Game gets **429** | Per-key rate limit; the SDK backs off. Raise `AVN_REQUESTS_PER_MINUTE` if many players share a key. |
| **503** responses | Check ClickHouse health, connection settings, passwords and free space in container logs. SDK clients retain batches and retry. |
| Events never show up, SDK says "offline" | Device has no connectivity, or the endpoint URL in the SDK config is wrong (check `AVNGameAnalytics.LastStatus`). |
| `country` is always `null` | Not behind Cloudflare, or a proxy drops the `CF-IPCountry` header. |
| Admin hangs: **503** "Exceeded concurrency limit", `unhealthy`, almost no CPU | Requests are stuck waiting on something. **Before restarting**, run `docker compose kill -s USR1 admin`, then `docker compose logs --tail 400 admin`: it prints every thread's stack (what each request is waiting on) and keeps running. Save that output, then restart. |

## Running without Docker

Needs Python 3.12+, Node 20+ and the pinned ClickHouse server. `scripts/setup.sh` installs dependencies and caches the local test/dev binary. Configure `AVN_CLICKHOUSE_URL` and both user credentials for a separately managed server.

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

The worker records database-health samples only; ClickHouse answers events directly.
There is no facts backfill, summary rebuild, checkpoint or scan pool.

## Upgrading from 0.2.0 to 0.2.1

Existing installations need a one-time rebuild of `events` before starting the upgraded
services. Fresh 0.2.1 databases already use monthly partitions. Back up ClickHouse first
and allow free disk space for another copy of the active `events` table plus merge overhead.

1. Check out the 0.2.1 code and build the shared app image while the existing services run.
   Keep the existing Compose environment and ClickHouse storage settings.

   ```bash
   docker compose build admin
   ```

2. Stop the app services and any other writers to this database. Leave ClickHouse running.
   Run the migration once, from the new image. Games queue events and retry during the pause.

   ```bash
   docker compose stop ingest admin worker
   docker compose run --rm --no-deps admin python -m avn_analytics.ch.repartition --writers-stopped
   ```

   The command copies one old game-month partition at a time with a 1 GiB query memory cap.
   It copies the logical rows (`FINAL` collapses pending retry copies), checks counts for
   every game, and swaps the tables atomically. If a copy or check fails, keep writers stopped
   and rerun after fixing the error. The command restarts an incomplete copy from the intact
   source. A rerun after a completed swap leaves the live and backup tables alone.

3. After the command reports success, start the updated services and check new collection,
   dashboards, and worker health.

   ```bash
   docker compose up -d --wait ingest admin worker
   ```

4. The original table is kept as `events_before_month_partition` in `AVN_CLICKHOUSE_DATABASE`.
   After verifying the upgrade, check `system.detached_parts` for this table and preserve
   anything you still need. Older game deletions may have left recoverable detached parts there.
   When the backup is no longer needed, use `DROP TABLE events_before_month_partition` in
   the configured database.

Keep 0.2.0 app services stopped once the tables have been swapped. Their game-deletion code
assumes every partition belongs to just one game. If you need to roll back before restarting
writers, exchange the two tables back from the configured database before running 0.2.0.
After new writes arrive, the backup is a historical copy and swapping it back would hide those writes.

## Upgrading from 0.1.x

Complete event backfill and verification with the migration tools shipped in **0.1.x** first.
The 0.2.0 package removes these tools and cannot read the old databases.

1. Stop the ingest, admin and worker services. Keep ClickHouse running; no app writer may run
   while records are copied.
2. Using the **0.1.x code and Python environment**, configure `AVN_DATA_DIR` to the old source
   and the ClickHouse connection/credentials to the destination. Run:

   ```bash
   python -m avn_analytics.ch.copy_records
   python -m avn_analytics.ch.copy_records --verify-only
   ```

   Both commands must succeed. Do not start 0.2.0 against incomplete events or records.
3. Deploy **0.2.0**, remove the old store switches and SQLite/summary/archive settings from the
   deployment environment, and start ClickHouse, ingest, admin and worker. Check collection,
   games, pages, exports, NutBot/MCP and worker health. There is one storage path and no rollback
   to 0.1.x; problems are fixed forward.
4. The owner removes the old SQLite files **by hand**: `registry.sqlite3`, per-game `.sqlite3`
   files and their `-wal`/`-shm` sidecars, `sqlite-tmp/` and `deleted/`, plus any old archive gateway.
   No old SQLite copy is retained. Agents never remove real data directories.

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
