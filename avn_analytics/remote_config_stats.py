"""Bounded in-process Remote Config counters and their read model.

Only SHA-256 player tokens leave the process. Counters are best effort: a full buffer or a
ClickHouse failure drops telemetry and never changes a config answer.
"""

import hashlib
import json
import logging
import threading
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from . import remote_config

logger = logging.getLogger(__name__)
FLUSH_SECONDS = 30
MAX_BUCKETS = 20_000
MAX_PLAYER_BUCKETS = 100_000


class DeliveryBuffer:
    """A bounded, thread-safe request buffer. Each key holds counts and hashed unique players."""

    def __init__(self, max_buckets=MAX_BUCKETS, max_player_buckets=MAX_PLAYER_BUCKETS):
        self.max_buckets = max_buckets
        self.max_player_buckets = max_player_buckets
        self._lock = threading.Lock()
        self._rows = {}
        self._pairs = 0
        self.dropped = 0

    @staticmethod
    def player_hash(player):
        return hashlib.sha256(str(player).encode()).hexdigest()

    def record(self, game_id, request, outcome, version=0, variables=None, player=None, now=None):
        moment = now or datetime.now(UTC)
        hour = moment.replace(minute=0, second=0, microsecond=0)
        common = (
            str(game_id),
            hour,
            int(version or 0),
            _dim(request.get("app_version")),
            _dim(request.get("platform")),
        )
        player_hash = self.player_hash(player) if player else ""
        additions = [("request", outcome, "", "", common)]
        if outcome == "served":
            additions.extend(
                ("variable", "served", key, source, common)
                for key, source in (variables or {}).items()
            )
        with self._lock:
            for kind, result, key, source, dimensions in additions:
                bucket = (*dimensions, kind, result, key, source)
                current = self._rows.get(bucket)
                if current is None:
                    if len(self._rows) >= self.max_buckets:
                        self.dropped += 1
                        continue
                    current = [0, set()]
                    self._rows[bucket] = current
                current[0] += 1
                if player_hash and player_hash not in current[1]:
                    if self._pairs >= self.max_player_buckets:
                        self.dropped += 1
                    else:
                        current[1].add(player_hash)
                        self._pairs += 1

    def drain(self):
        with self._lock:
            rows, self._rows = self._rows, {}
            self._pairs = 0
            dropped, self.dropped = self.dropped, 0
        batch = []
        for dimensions, (requests, players) in rows.items():
            # Put each bucket's request count on one row and zero on its other hashed players.
            hashes = sorted(players) or [""]
            for index, player_hash in enumerate(hashes):
                batch.append((*dimensions, requests if index == 0 else 0, player_hash))
        return batch, dropped

    def flush(self, clickhouse):
        rows, dropped = self.drain()
        if dropped:
            logger.warning("Dropped %d bounded Remote Config stat entries", dropped)
        if not rows:
            return 0
        try:
            clickhouse.writer.insert(
                "config_delivery_stats",
                rows,
                column_names=(
                    "game_id",
                    "hour",
                    "config_version",
                    "app_version",
                    "platform",
                    "kind",
                    "outcome",
                    "variable_key",
                    "value_source",
                    "requests",
                    "player_hash",
                ),
                settings={"async_insert": 0},
            )
            return len(rows)
        except Exception as error:  # telemetry must not become a config availability dependency
            logger.warning("Could not flush Remote Config stats (%s)", type(error).__name__)
            return 0


def _dim(value):
    return str(value or "unknown")[:128]


def _words(applied, served, missed):
    if not served and not applied and not missed:
        return "No config fetches yet; publish a config and run a build with the SDK."
    if missed and not served:
        return f"The server recorded {missed:,} missed config fetches and no successful deliveries."
    players = applied
    sentence = (
        f"The server answered {served:,} config fetches; the SDK reported "
        f"{players:,} applied launches."
    )
    if missed:
        sentence += f" {missed:,} server-side fetches were missed."
    return sentence


def read(storage, game_id, days=7, now=None):
    """Combine server receipt counters with SDK launch/failure reports for the Delivery page."""
    days = max(1, min(90, int(days)))
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    game_id = str(game_id)
    server = storage.records.query(
        """SELECT toDate(hour) AS day, kind, outcome, config_version, app_version, platform,
                  variable_key, value_source, sum(requests) AS requests,
                  uniqExactIf(player_hash, player_hash != '') AS players
           FROM config_delivery_stats
           WHERE game_id = %s AND hour >= toDateTime64(%s, 6, 'UTC')
           GROUP BY day, kind, outcome, config_version, app_version, platform,
                    variable_key, value_source""",
        [game_id, since.isoformat()],
    )
    events = storage.records.query(
        """SELECT toDate(client_time) AS day, params['STATE'] AS state,
                  params['SOURCE'] AS source, params['REASON'] AS reason,
                  params['CONFIG_VERSION'] AS config_version,
                  uniqExact(event_id) AS events,
                  countIf(params['FETCH_MS'] != '') AS latency_samples
           FROM events
           WHERE game_id = %s AND name = %s AND event_date >= toDate(%s)
             AND client_time >= toDateTime64(%s, 6, 'UTC')
           GROUP BY day, state, source, reason, config_version""",
        [game_id, remote_config.CONFIG_EVENT, since.date().isoformat(), since.isoformat()],
    )
    current = remote_config.newest_version(storage, game_id)
    latest_version = int(current["version"]) if current else None
    variables = remote_config.variables(storage, game_id)
    variable_rows = {}
    app_rows, platform_rows, server_days = {}, {}, defaultdict(lambda: defaultdict(int))
    served = players = missed = 0
    sources, server_missed = defaultdict(int), defaultdict(int)
    for row in server:
        count = int(row["requests"])
        day = str(row["day"])
        if row["kind"] == "request":
            if row["outcome"] == "served":
                served += count
                players += int(row["players"])
                server_days[day]["served"] += count
            else:
                missed += count
                server_missed[row["outcome"]] += count
                server_days[day]["missed"] += count
            for grouping, dim in ((app_rows, row["app_version"]), (platform_rows, row["platform"])):
                item = grouping.setdefault(dim, {"served": 0, "missed": 0, "latest": 0})
                item["served" if row["outcome"] == "served" else "missed"] += count
                if (
                    row["outcome"] == "served"
                    and latest_version is not None
                    and int(row["config_version"]) == latest_version
                ):
                    item["latest"] += count
        elif row["kind"] == "variable":
            key = row["variable_key"]
            item = variable_rows.setdefault(
                key, {"fetches": 0, "players": 0, "mix": defaultdict(int)}
            )
            item["fetches"] += count
            item["players"] += int(row["players"])
            item["mix"][row["value_source"]] += count
            sources[row["value_source"]] += count
    by_day = defaultdict(
        lambda: {
            "served": 0,
            "fresh": 0,
            "cached": 0,
            "default": 0,
            "failures": 0,
            "failure_reasons": defaultdict(int),
        }
    )
    fail_reasons, fallback = defaultdict(int), defaultdict(int)
    for row in events:
        day = str(row["day"])
        state, source = row["state"], row["source"]
        item = by_day[day]
        count = int(row["events"])
        if state == "Applied" and row["config_version"]:
            item["served"] += count
            if source in ("fresh", "cached", "default"):
                item[source] += count
            if source in ("cached", "default"):
                fallback[source] += count
        elif state == "FetchFailed" and row["reason"] in remote_config.FETCH_REASONS:
            item["failures"] += count
            item["failure_reasons"][row["reason"]] += count
            fail_reasons[row["reason"]] += count
    version_rows = storage.records.query(
        """SELECT version, snapshot, published_at FROM rc_versions
           WHERE game_id = %s ORDER BY version""",
        [game_id],
    )
    published_change = {}
    previous = {}
    for version in version_rows:
        snapshot = json.loads(version["snapshot"])
        config = snapshot.get("config", {})
        current_vars = config.get("variables", {})
        current_keys = set(current_vars)
        current_keys.update(
            override.get("key") for override in config.get("overrides", []) if override.get("key")
        )
        current_keys.update(
            key for test in snapshot.get("experiments", []) for key in test.get("keys", [])
        )
        current = {}
        for key in current_keys:
            value = {
                "variable": current_vars.get(key),
                "overrides": [
                    override
                    for override in config.get("overrides", [])
                    if override.get("key") == key
                ],
                "tests": [
                    {
                        "id": test.get("id"),
                        "variants": [
                            {"id": arm.get("id"), "value": arm.get("values", {}).get(key)}
                            for arm in test.get("variants", [])
                            if key in arm.get("values", {})
                        ],
                    }
                    for test in snapshot.get("experiments", [])
                    if key in test.get("keys", [])
                ],
            }
            current[key] = value
            if previous.get(key) != value:
                published_change[key] = {
                    "version": int(version["version"]),
                    "at": str(version["published_at"]),
                }
        previous = current
    player_counts = storage.records.query(
        """SELECT variable_key AS key,
                  uniqExactIf(player_hash, player_hash != '') AS players
           FROM config_delivery_stats
           WHERE game_id = %s AND kind = 'variable'
             AND hour >= toDateTime64(%s, 6, 'UTC')
           GROUP BY key""",
        [game_id, since.isoformat()],
    )
    actual_players = {row["key"]: int(row["players"]) for row in player_counts}
    total_player = storage.records.query(
        """SELECT uniqExactIf(player_hash, player_hash != '') AS players
           FROM config_delivery_stats
           WHERE game_id = %s AND kind = 'request' AND outcome = 'served'
             AND hour >= toDateTime64(%s, 6, 'UTC')""",
        [game_id, since.isoformat()],
    )
    players = int(total_player[0]["players"]) if total_player else 0
    table = []
    for key, item in variable_rows.items():
        table.append(
            {
                "key": key,
                "type": variables.get(key, {}).get("type", "unknown"),
                "fetches": item["fetches"],
                "players": actual_players.get(key, 0),
                "value_mix": dict(item["mix"]),
                "last_published_change": published_change.get(key),
            }
        )
    table.sort(key=lambda item: (-item["fetches"], item["key"]))
    app_versions = _dimension_rows(app_rows)
    platforms = _dimension_rows(platform_rows)
    trend_days = []
    for index in range(days - 1, -1, -1):
        day = (now.date() - timedelta(days=index)).isoformat()
        trend_days.append(
            {
                "day": day,
                **by_day[day],
                "failure_reasons": dict(by_day[day]["failure_reasons"]),
                "server_served": server_days[day]["served"],
                "server_missed": server_days[day]["missed"],
            }
        )
    applied = sum(
        int(row["events"]) for row in events if row["state"] == "Applied" and row["config_version"]
    )
    failed = sum(int(row["events"]) for row in events if row["state"] == "FetchFailed")
    latency = storage.records.query(
        """SELECT quantile(0.5)(toFloat64OrNull(params['FETCH_MS'])) AS median_ms,
                  quantile(0.95)(toFloat64OrNull(params['FETCH_MS'])) AS p95_ms
           FROM events
           WHERE game_id = %s AND name = %s AND params['STATE'] = 'Applied'
             AND params['CONFIG_VERSION'] != '' AND event_date >= toDate(%s)
             AND client_time >= toDateTime64(%s, 6, 'UTC')""",
        [game_id, remote_config.CONFIG_EVENT, since.date().isoformat(), since.isoformat()],
    )
    median_ms = latency[0]["median_ms"] if latency else None
    p95_ms = latency[0]["p95_ms"] if latency else None
    return {
        "days": days,
        "published_version": latest_version,
        "totals": {
            "served": served,
            "players": players,
            "missed": missed,
            "applied": applied,
            "client_failures": failed,
        },
        "summary": _words(applied, served, missed),
        "trend": trend_days,
        "latency": {"median_ms": median_ms, "p95_ms": p95_ms},
        "variables": table,
        "by_app_version": app_versions,
        "by_platform": platforms,
        "missed_breakdown": {
            "client_failures": dict(fail_reasons),
            "fallback_launches": dict(fallback),
            "server": dict(server_missed),
        },
        "value_sources": dict(sources),
    }


def _dimension_rows(rows):
    result = []
    for name, item in rows.items():
        total = item["served"] + item["missed"]
        result.append(
            {
                "name": name,
                "served": item["served"],
                "missed": item["missed"],
                "failure_rate": item["missed"] / total if total else None,
                "latest_percent": 100 * item["latest"] / item["served"] if item["served"] else None,
                "latest": item["latest"],
            }
        )
    return sorted(result, key=lambda item: (-item["served"] - item["missed"], item["name"]))
