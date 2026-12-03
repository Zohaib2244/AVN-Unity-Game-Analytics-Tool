"""Synthetic benchmark for the dashboards: how long each page takes, and what it costs.

Everything happens in a scratch directory this script creates (never a real data directory):

    scripts/benchmark.py generate --events 250000 --dir ~/temp/scratch/avn-bench/250k
    scripts/benchmark.py summaries --dir ~/temp/scratch/avn-bench/250k
    scripts/benchmark.py measure  --dir ~/temp/scratch/avn-bench/250k [--mode facts] [--json out]
    scripts/benchmark.py ingest   --dir ~/temp/scratch/avn-bench/250k --seconds 20
    scripts/benchmark.py facts    --dir ~/temp/scratch/avn-bench/250k
    scripts/benchmark.py plans    --dir ~/temp/scratch/avn-bench/250k
    scripts/benchmark.py compare  --dir ~/temp/scratch/avn-bench/250k [--mode facts]

generate writes a deterministic synthetic game (tests/synthetic.py) through the real ingest code.
It checks the free disk space first and refuses a size that would leave the disk short.

summaries builds every kept summary (summaries.registered()) to the newest fact, as the worker
would, and prints how long each took and its tables' size. Measure after it to time the kept
reads; with AVN_LEVEL_ROLLUP=false (or before it) the pages read the facts as before.

measure times each page over 7, 30 and 90 days (or --ranges) in a fresh process with the cache off
(the underlying computation), once right after evicting the database from the operating system's
page cache ("cold disk") and then warm; then the same request over HTTP with the cache on, first
and repeated. Each process reports its peak memory. --mode picks the dashboards' read path
(AVN_ANALYTICS_READ_MODE) where the version being measured has one.

ingest measures event ingestion (throughput and latency) alone and while another process keeps
the dashboards busy, and checks that every accepted event was stored exactly once.

facts copies a game written before analytics facts existed into its facts (timing the backfill
and verification) and reports how much larger the compacted database becomes.

plans prints SQLite's query plan for every statement the pages run. compare asks the frozen
reference (tests/reference) and the current code the same questions and lists any differences.

Run it with the project's environment: `. scripts/_env.sh && .venv/bin/python scripts/benchmark.py`.
"""

import argparse
import json
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from synthetic import ANCHOR, DICTIONARY, generate  # noqa: E402

from avn_analytics.models import timestamp  # noqa: E402

MARKER = ".avn-benchmark"
BYTES_PER_EVENT = 2048  # raw event, its indexes and derived analytics data, with headroom
RESERVE = 5 * 1024**3  # never leave less than this free on the disk
HIDE_TEST = {"exclude_environments": ["editor", "development", "test", "debug"]}
FILTERS = {"default": HIDE_TEST, "us_android": {"countries": ["US"], "platforms": ["android"]}}
RANGES = tuple(int(day) for day in os.environ.get("AVN_BENCH_RANGES", "7,30,90").split(","))
DEFAULT_PAGES = (
    "overview",
    "facets",
    "players",
    "mapping_status",
    "levels",
    "levels_first",
    "level_players",
    "timeline",
    "story",
)


def storage_for(directory, **options):
    from avn_analytics.auth import Accounts
    from avn_analytics.config import Settings
    from avn_analytics.storage import Storage

    options.setdefault("analytics_read_mode", os.environ.get("AVN_ANALYTICS_READ_MODE", "legacy"))
    # AVN_EVENT_DAY_ROLLUP=0 measures the same pages reading every event (the "before").
    options.setdefault(
        "event_day_rollup",
        os.environ.get("AVN_EVENT_DAY_ROLLUP", "true").lower() not in ("0", "false", "no"),
    )
    options.setdefault(
        "player_rollup", os.environ.get("AVN_PLAYER_ROLLUP", "true").lower() not in ("0", "false")
    )
    options.setdefault("level_rollup", os.environ.get("AVN_LEVEL_ROLLUP", "true") == "true")
    settings = Settings(data_dir=Path(directory), admin_token="b" * 40, **options)
    storage = Storage(settings)
    storage.initialize()
    Accounts(storage, settings).initialize()
    return storage


def checked(directory):
    """The benchmark directory, refusing anything this script did not create."""
    directory = Path(directory).expanduser().resolve()
    if not (directory / MARKER).exists():
        sys.exit(f"{directory} is not a benchmark directory (no {MARKER}); run generate first")
    return directory


def game_of(storage):
    games = storage.list_games()
    if len(games) != 1:
        sys.exit("A benchmark directory holds exactly one game")
    return games[0]["id"]


def window(days):
    return timestamp(ANCHOR - timedelta(days=days)), timestamp(ANCHOR)


def database_bytes(storage, game_id):
    return {
        path.name.rsplit(".", 1)[-1]: path.stat().st_size
        for path in storage.game_files(game_id)
        if path.exists()
    }


# ---- generate


def command_generate(options):
    directory = Path(options.dir).expanduser().resolve()
    if directory.exists() and any(directory.iterdir()):
        sys.exit(f"{directory} is not empty; pick a new directory")
    parent = directory if directory.exists() else directory.parent
    parent.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(parent)
    needed = options.events * BYTES_PER_EVENT
    if usage.free - needed < max(RESERVE, usage.total // 10):
        sys.exit(
            f"Not generating {options.events:,} events: they need about {needed / 1e9:.1f} GB and "
            f"{usage.free / 1e9:.1f} GB is free, which would leave the disk short. "
            "Record this as the limit of this machine, or use a larger scratch disk."
        )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MARKER).write_text(f"synthetic benchmark data ({options.shape}); safe to delete\n")
    from avn_analytics.models import Batch, EventDefinition, GameCreate

    storage = storage_for(directory)
    game = storage.register_game(
        GameCreate(name="Benchmark", bundle_id="com.avn.benchmark", platform="android")
    )
    game_id = game["id"]
    with storage.connect(storage.game_path(game_id)) as connection:
        for name, definition in DICTIONARY.items() if options.shape == "classic" else ():
            storage.write_definition(connection, name, EventDefinition.model_validate(definition))
        connection.execute(
            "INSERT INTO environment_fixes (from_environment, to_environment, app_version, build,"
            " note, created_at) VALUES ('development', 'production', NULL, '103', '', ?)",
            (timestamp(),),
        )
    began = time.perf_counter()
    stored = 0
    if options.shape in ("sdk", "players"):
        from synthetic_sdk import generate as generator

        extra = {"lifecycle": options.shape == "players"}
    else:
        generator, extra = generate, {}
    for country, batch in generator(options.events, seed=options.seed, days=options.days, **extra):
        stored += storage.ingest(game_id, Batch.model_validate(batch), country=country)["accepted"]
        if stored // 100_000 != (stored - len(batch["events"])) // 100_000:
            print(f"  {stored:,} events ({time.perf_counter() - began:.0f} s)", flush=True)
    seconds = time.perf_counter() - began
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"{stored:,} events in {seconds:.0f} s ({stored / seconds:,.0f}/s) into {directory}")
    print("database bytes:", database_bytes(storage, game_id))
    build_summaries(storage, game_id)
    print("database bytes with the kept rows:", database_bytes(storage, game_id))


def build_summaries(storage, game_id):
    """What the analytics worker does: bring every kept summary up to the newest fact, so reads
    measure the steady state rather than a first backfill."""
    from avn_analytics import summaries

    began = time.perf_counter()
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        for module in summaries.registered():
            module.SUMMARY.refresh(connection, max_rows=10**12, chunk_rows=summaries.CHUNK_ROWS)
            print(f"  {module.SUMMARY.name} kept up to {module.SUMMARY.current(connection)}")
    print(f"kept rows built in {time.perf_counter() - began:.0f} s", flush=True)


def heaviest_player(storage, game_id, directory):
    remembered = directory / "heaviest-player.txt"
    if remembered.exists():
        return remembered.read_text().strip()
    with storage.connect(storage.game_path(game_id)) as connection:
        start, end = window(30)
        player = connection.execute(
            "SELECT coalesce(json_extract(payload, '$.user_id'), json_extract(payload,"
            " '$.device_id')) AS player FROM events WHERE client_ts>=? AND client_ts<?"
            " GROUP BY player ORDER BY count(*) DESC LIMIT 1",
            (start, end),
        ).fetchone()["player"]
    remembered.write_text(player)
    return player


def pages(storage, game_id, directory):
    """name -> (function(start, end, filters), depends on the range?)."""
    from avn_analytics import (
        acquisition,
        ads,
        churn_risk,
        cleanup,
        counting,
        events,
        game_setup,
        insights,
        journeys,
        level_attempts,
        level_difficulty,
        player_chips,
        segment_performance,
        segments,
        separators,
        session_report,
        stability,
        systems,
        website,
    )

    player = heaviest_player(storage, game_id, directory)
    paid = {"segments": segments.parse({"media_source": ["googleadwords_int", "applovin_int"]})}
    steps = [{"event": "session_start"}, {"event": "session_end"}]
    saved = [
        {"id": "active", "definition": {"chips": [{"kind": "sessions", "min": 2}]}},
        {
            "id": "banner",
            "definition": {"chips": [{"kind": "ad_format", "values": ["Banner"]}]},
        },
    ]
    level_done = [{"param": "STATE", "op": "eq", "value": "Completed"}]
    reads = {
        "sessions": (lambda s, e, f: session_report.report(storage, game_id, s, e, f), True),
        "funnel": (
            lambda s, e, f: insights.funnel(storage, game_id, s, e, {"steps": steps, "filters": f}),
            True,
        ),
        "journeys": (
            lambda s, e, f: journeys.journeys(
                storage, game_id, s, e, {"steps": steps, "filters": f}
            ),
            True,
        ),
        "journey_players": (
            lambda s, e, f: journeys.journey_players(
                storage,
                game_id,
                s,
                e,
                {"steps": steps, "filters": f, "target": {"exit": "__start__"}},
            ),
            True,
        ),
        "environment_fixes": (lambda s, e, f: insights.environment_fixes(storage, game_id), False),
        "versions": (lambda s, e, f: cleanup.versions(storage, game_id), False),
        "mappings": (lambda s, e, f: events.mappings(storage, game_id), False),
        "event_detail": (
            lambda s, e, f: events.detail(storage, game_id, "session_start", s, e, f),
            True,
        ),
        "chip_options": (lambda s, e, f: player_chips.options(storage, game_id), False),
        "group_counts": (
            lambda s, e, f: player_chips.counts(storage, game_id, s, e, f, saved),
            True,
        ),
        "workspace_totals": (lambda s, e, f: website.overview(storage), False),
        "catalog": (lambda s, e, f: insights.catalog(storage, game_id, s, e, f), True),
        "game_setup": (lambda s, e, f: game_setup.setup(storage, game_id, s, e), True),
        "ads_revenue": (
            lambda s, e, f: ads.revenue(storage, game_id, s, e, f, "network", 15, "format"),
            True,
        ),
        "ads_health": (lambda s, e, f: ads.health(storage, game_id, s, e, f, "format"), True),
        "economy_powerups": (
            lambda s, e, f: systems.economy(storage, game_id, s, e, f, "powerups"),
            True,
        ),
        "store": (lambda s, e, f: systems.store(storage, game_id, s, e, f), True),
        "stability": (lambda s, e, f: stability.stability(storage, game_id, s, e, f, "none"), True),
        "performance": (
            lambda s, e, f: segment_performance.report(storage, game_id, s, e, f, 1),
            True,
        ),
        "count_events": (
            lambda s, e, f: counting.count_events(
                storage, game_id, s, e, f, "LEVEL_ANALYSIS", where=level_done, group_by=["day"]
            ),
            True,
        ),
        "compare_versions": (lambda s, e, f: _compare_versions(storage, game_id, s, e, f), True),
        # the player readers (WS5): retention, churn risk, Acquisition, who stays, segments, chips
        "retention": (lambda s, e, f: insights.retention(storage, game_id, s, e, f, 0), True),
        "churn": (lambda s, e, f: churn_risk.at_risk(storage, game_id, "any", 100), False),
        "acquisition": (lambda s, e, f: acquisition.acquisition(storage, game_id, s, e, f), True),
        "ltv": (lambda s, e, f: acquisition.ltv(storage, game_id, s, e, f), True),
        "who_stays": (lambda s, e, f: separators.analyse(storage, game_id, s, e, f, "day_7"), True),
        "ad_impact": (lambda s, e, f: ads.impact(storage, game_id, s, e, f), True),
        "overview_segment": (
            lambda s, e, f: insights.summary(storage, game_id, s, e, {**f, **paid}, 0),
            True,
        ),
        "players_segment": (
            lambda s, e, f: insights.players(storage, game_id, s, e, {**f, **paid}),
            True,
        ),
        "chip_members": (
            lambda s, e, f: player_chips.members(
                storage, game_id, [{"kind": "media_source", "values": ["googleadwords_int"]}]
            ),
            False,
        ),
        "overview": (lambda s, e, f: insights.summary(storage, game_id, s, e, f, 0), True),
        "facets": (lambda s, e, f: insights.facets(storage, game_id, s, e), True),
        "players": (lambda s, e, f: insights.players(storage, game_id, s, e, f), True),
        "mapping_status": (lambda s, e, f: events.mapping_status(storage, game_id), False),
        "levels": (lambda s, e, f: journeys.level_progress(storage, game_id, s, e, f), True),
        "levels_first": (
            lambda s, e, f: journeys.level_progress(storage, game_id, s, e, f, "first_session"),
            True,
        ),
        "level_players": (
            lambda s, e, f: journeys.level_players(storage, game_id, s, e, f, 3),
            True,
        ),
        "level_features": (
            lambda s, e, f: journeys.level_features(storage, game_id, s, e, f),
            True,
        ),
        "level_attempts": (
            lambda s, e, f: level_attempts.attempts(storage, game_id, s, e, f, 3),
            True,
        ),
        "level_designs": (
            lambda s, e, f: level_attempts.designs(storage, game_id, s, e, f),
            True,
        ),
        "level_outliers": (
            lambda s, e, f: level_difficulty.find(storage, game_id, s, e, f),
            True,
        ),
        "where_it_breaks": (
            lambda s, e, f: segment_performance.report(storage, game_id, s, e, f),
            True,
        ),
        "timeline": (
            lambda s, e, f: insights.journey(storage, game_id, player, s, e),
            True,
        ),
        "story": (
            lambda s, e, f: journeys.player_story(storage, game_id, player, s, e),
            True,
        ),
    }
    reads["journey_players_warm"] = reads["journey_players"]
    return reads


def _compare_versions(storage, game_id, start, end, filters):
    from avn_analytics import cleanup, compare

    versions = [row["app_version"] for row in cleanup.versions(storage, game_id)["versions"]]
    if len(versions) < 2:
        return None
    return compare.versions(storage, game_id, start, end, filters, versions[0], versions[1])


def peak_megabytes():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def evict(storage, game_id):
    """Ask the kernel to drop the database's cached pages (no root needed for our own files)."""
    for path in storage.game_files(game_id):
        if path.exists():
            descriptor = os.open(path, os.O_RDONLY)
            try:
                os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(descriptor)


def command_one(options):
    """Prints one JSON line: the page's computation time and this process's peak memory."""
    directory = checked(options.dir)
    os.environ["AVN_ANALYTICS_READ_MODE"] = options.mode  # storage_for reads it
    warm_journey = options.page == "journey_players_warm"
    storage = storage_for(directory, read_cache_seconds=60 if warm_journey else 0)
    game_id = game_of(storage)
    reads = pages(storage, game_id, directory)
    function, _ = reads[options.page]
    start, end = window(options.days)
    if options.cold:
        evict(storage, game_id)
    filters = FILTERS[options.filter]
    if warm_journey:
        reads["journeys"][0](start, end, filters)
    before = peak_megabytes()
    began = time.perf_counter()
    try:
        function(start, end, filters)
        error = None
    except Exception as failure:  # report it; the summary shows which page failed
        error = f"{type(failure).__name__}: {failure}"
    seconds = time.perf_counter() - began
    print(
        json.dumps(
            {
                "seconds": round(seconds, 3),
                "peak_mb": round(peak_megabytes(), 1),
                "base_mb": round(before, 1),
                "error": error,
            }
        )
    )


def run_one(directory, page, days, filters, mode, cold=False):
    environment = {**os.environ, "AVN_ANALYTICS_READ_MODE": mode}
    command = [
        sys.executable,
        __file__,
        "_one",
        "--dir",
        str(directory),
        "--page",
        page,
        "--days",
        str(days),
        "--filter",
        filters,
    ] + (["--cold"] if cold else [])
    output = subprocess.run(command, env=environment, capture_output=True, text=True, check=True)
    return json.loads(output.stdout.strip().splitlines()[-1])


def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def http_timings(directory, page, days, mode, repeats):
    """The same page through the admin API with the response cache on: first, then repeated."""
    os.environ["AVN_ANALYTICS_READ_MODE"] = mode
    from fastapi.testclient import TestClient

    from avn_analytics.api import create_app
    from avn_analytics.config import Settings

    settings = Settings(
        data_dir=directory, admin_token="b" * 40, read_cache_seconds=60, analytics_read_mode=mode
    )
    storage = storage_for(directory)
    game_id = game_of(storage)
    first_day = (ANCHOR - timedelta(days=days)).date().isoformat()
    last_day = (ANCHOR - timedelta(days=1)).date().isoformat()
    paths = {
        "overview": "insights/summary",
        "levels": "insights/levels",
        "players": "insights/players",
        "facets": "insights/facets",
    }
    query = {"start": first_day, "end": last_day, "not_env": HIDE_TEST["exclude_environments"]}
    if page == "facets":
        query.pop("not_env")
    url = f"/v1/games/{game_id}/{paths[page]}"
    times = []
    with TestClient(create_app(settings, admin=True)) as client:
        for _ in range(repeats + 1):
            began = time.perf_counter()
            response = client.get(
                url, params=query, headers={"Authorization": "Bearer " + "b" * 40}
            )
            times.append(time.perf_counter() - began)
            response.raise_for_status()
    return {"first": round(times[0], 3), "repeat_p95": round(percentile(times[1:], 0.95), 4)}


def command_http(options):
    print(
        json.dumps(http_timings(checked(options.dir), options.page, options.days, options.mode, 10))
    )


def command_measure(options):
    directory = checked(options.dir)
    storage = storage_for(directory)
    game_id = game_of(storage)
    names = pages(storage, game_id, directory)
    chosen = options.pages.split(",") if options.pages else DEFAULT_PAGES
    results = {
        "mode": options.mode,
        "database_bytes": database_bytes(storage, game_id),
        "events": events_count(storage, game_id),
        "pages": [],
        "http": [],
    }
    print(f"{results['events']:,} events · mode {options.mode} · {results['database_bytes']}")
    print(
        f"{'page':<15}{'days':>5} {'filter':<11}{'cold disk':>10}{'warm':>9}{'p95':>9}"
        f"{'peak MB':>9}"
    )
    for page in chosen:
        ranged = names[page][1]
        for days in options.ranges if ranged else (30,):
            for filters in FILTERS if days == 30 else ("default",):
                cold = run_one(directory, page, days, filters, options.mode, cold=True)
                warm = [
                    run_one(directory, page, days, filters, options.mode)
                    for _ in range(options.runs)
                ]
                seconds = [item["seconds"] for item in warm]
                row = {
                    "page": page,
                    "days": days,
                    "filter": filters,
                    "cold_disk": cold["seconds"],
                    "warm_median": statistics.median(seconds),
                    "warm_p95": percentile(seconds, 0.95),
                    "peak_mb": max(item["peak_mb"] for item in [cold, *warm]),
                    "base_mb": min(item["base_mb"] for item in [cold, *warm]),
                    "error": cold["error"] or warm[0]["error"],
                }
                results["pages"].append(row)
                print(
                    f"{page:<15}{days:>5} {filters:<11}{row['cold_disk']:>9.2f}s"
                    f"{row['warm_median']:>8.2f}s{row['warm_p95']:>8.2f}s{row['peak_mb']:>9.0f}"
                    + (f"  {row['error']}" if row["error"] else ""),
                    flush=True,
                )
    for page in ("overview", "levels", "players", "facets"):
        if page not in chosen:
            continue
        command = [
            sys.executable,
            __file__,
            "_http",
            "--dir",
            str(directory),
            "--page",
            page,
            "--days",
            "30",
            "--mode",
            options.mode,
        ]
        output = subprocess.run(command, capture_output=True, text=True, check=True)
        timing = {"page": page, **json.loads(output.stdout.strip().splitlines()[-1])}
        results["http"].append(timing)
        print(
            f"HTTP {page:<10} first request after start {timing['first']:.2f}s, "
            f"repeated (cache) p95 {timing['repeat_p95'] * 1000:.1f} ms",
            flush=True,
        )
    if options.json:
        Path(options.json).write_text(json.dumps(results, indent=2) + "\n")


def events_count(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return connection.execute("SELECT count(*) FROM events").fetchone()[0]


# ---- ingest under dashboard load


def command_dashboard_load(options):
    """Keeps the heavy pages busy until killed (the background half of `ingest`)."""
    directory = checked(options.dir)
    storage = storage_for(directory, read_cache_seconds=0)
    game_id = game_of(storage)
    names = pages(storage, game_id, directory)
    start, end = window(30)
    while True:
        for page in ("overview", "levels", "players"):
            names[page][0](start, end, HIDE_TEST)


def ingest_round(client, key, seconds, seed):
    """Sends 100-event batches for `seconds`; every tenth batch is resent (an SDK retry)."""
    from synthetic import generate as more

    latencies, accepted, duplicates, expected_duplicates, sent = [], 0, 0, 0, 0
    batches = more(10_000_000, seed=seed, days=30, batch_size=100)
    began = time.perf_counter()
    previous = None
    count = 0
    while time.perf_counter() - began < seconds:
        count += 1
        if previous is not None and count % 10 == 0:
            batch, expected_duplicates = previous, expected_duplicates + len(previous["events"])
        else:
            _, batch = next(batches)
            sent += len(batch["events"])
        moment = time.perf_counter()
        response = client.post("/v1/events", json=batch, headers={"X-API-Key": key})
        latencies.append(time.perf_counter() - moment)
        response.raise_for_status()
        body = response.json()
        accepted += body["accepted"]
        duplicates += body["duplicates"]
        previous = batch
    elapsed = time.perf_counter() - began
    return {
        "requests": len(latencies),
        "events_per_second": round(sent / elapsed),
        "p50_ms": round(1000 * percentile(latencies, 0.5), 1),
        "p95_ms": round(1000 * percentile(latencies, 0.95), 1),
        "p99_ms": round(1000 * percentile(latencies, 0.99), 1),
        "sent": sent,
        "accepted": accepted,
        "duplicates": duplicates,
        "expected_duplicates": expected_duplicates,
    }


def command_ingest(options):
    original = checked(options.dir)
    # Work on a copy, so the measured game stays the same size for every later run.
    with tempfile.TemporaryDirectory(prefix="avn-ingest-", dir=original.parent) as scratch:
        directory = Path(scratch) / "fixture"
        shutil.copytree(original, directory)
        ingest_into(directory, options)


def ingest_into(directory, options):
    from fastapi.testclient import TestClient

    from avn_analytics.api import create_app
    from avn_analytics.config import Settings

    storage = storage_for(directory)
    game_id = game_of(storage)
    key = storage.create_key(game_id, "benchmark")["api_key"]
    settings = Settings(data_dir=directory, requests_per_minute=10_000_000)
    report = {}
    with TestClient(create_app(settings)) as client:
        ingest_round(client, key, 2, seed=1000)  # warm-up, not reported
        before = events_count(storage, game_id)
        report["alone"] = ingest_round(client, key, options.seconds, seed=1001)
        load = subprocess.Popen(
            [sys.executable, __file__, "_load", "--dir", str(directory)],
            env={**os.environ, "AVN_ANALYTICS_READ_MODE": options.mode},
        )
        try:
            time.sleep(2)
            report["with_dashboards"] = ingest_round(client, key, options.seconds, seed=1002)
        finally:
            load.kill()
            load.wait()
        report["alone_again"] = ingest_round(client, key, options.seconds, seed=1003)
        stored = events_count(storage, game_id) - before
    accepted = sum(item["accepted"] for item in report.values())
    report["stored"] = stored
    report["exact"] = stored == accepted and all(
        item["duplicates"] == item["expected_duplicates"]
        for item in report.values()
        if isinstance(item, dict)
    )
    print(json.dumps(report, indent=2))
    if options.json:
        Path(options.json).write_text(json.dumps(report, indent=2) + "\n")


# ---- analytics facts: backfill time and disk cost


def vacuumed_bytes(path):
    """The database's size once compacted (VACUUM INTO a scratch copy; the original is kept)."""
    import sqlite3

    target = path.with_name(path.name + ".vacuumed")
    target.unlink(missing_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("VACUUM INTO ?", (str(target),))
    size = target.stat().st_size
    target.unlink()
    return size


def command_facts(options):
    """Backfill and verify the facts of the benchmark game, timing it and measuring the disk."""
    import sqlite3

    from avn_analytics import analytics

    directory = checked(options.dir)
    storage = storage_for(directory)
    game_id = game_of(storage)
    path = storage.game_path(game_id)
    with storage.connect(path) as connection:
        state = analytics.progress(connection)
    report = {"events": events_count(storage, game_id)}
    if not state["ready"]:
        with sqlite3.connect(path) as connection:  # the size without facts: drop a copy's
            target = path.with_name(path.name + ".without")
            target.unlink(missing_ok=True)
            connection.execute("VACUUM INTO ?", (str(target),))
        with sqlite3.connect(target) as connection:
            for kind, name in analytics.DERIVED:
                connection.execute(f"DROP {kind} IF EXISTS {name}")
        report["bytes_without_facts"] = vacuumed_bytes(target)
        target.unlink()
        began = time.perf_counter()
        phases = {}
        while not state["ready"]:
            moment = time.perf_counter()
            with storage.connect(path) as connection:
                phase = analytics.progress(connection)["phase"]
                state = analytics.step(connection)
            phases[phase] = phases.get(phase, 0) + time.perf_counter() - moment
        report["prepare_seconds"] = round(time.perf_counter() - began, 1)
        report["phase_seconds"] = {key: round(value, 1) for key, value in phases.items()}
    report["bytes_with_facts"] = vacuumed_bytes(path)
    if "bytes_without_facts" in report:
        report["growth_percent"] = round(
            100 * (report["bytes_with_facts"] / report["bytes_without_facts"] - 1), 1
        )
    print(json.dumps(report, indent=2))
    if options.json:
        Path(options.json).write_text(json.dumps(report, indent=2) + "\n")


def command_summaries(options):
    """Catch every kept summary up on the benchmark game, timing each and counting its rows."""
    from avn_analytics import summaries

    directory = checked(options.dir)
    storage = storage_for(directory)
    game_id = game_of(storage)
    report = {"events": events_count(storage, game_id), "summaries": {}}
    for module in summaries.registered():
        summary = module.SUMMARY
        began = time.perf_counter()
        chunks = 0
        with storage.connect(storage.game_path(game_id)) as connection:
            connection.isolation_level = None
            while summary.behind(connection) > 0:
                summary.refresh(connection, max_rows=summaries.CHUNK_ROWS)
                chunks += 1
            rows = {
                table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in summary.tables
            }
        report["summaries"][summary.name] = {
            "seconds": round(time.perf_counter() - began, 1),
            "chunks": chunks,
            "rows": rows,
        }
        print(summary.name, report["summaries"][summary.name], flush=True)
    print(json.dumps(report, indent=2))
    if options.json:
        Path(options.json).write_text(json.dumps(report, indent=2) + "\n")


# ---- query plans and answer comparison


def command_plans(options):
    directory = checked(options.dir)
    storage = storage_for(directory, read_cache_seconds=0)
    game_id = game_of(storage)
    names = pages(storage, game_id, directory)
    statements = []
    original = storage.connect

    def traced(path):
        context = original(path)

        class Traced:
            def __enter__(self):
                connection = context.__enter__()
                connection.set_trace_callback(statements.append)
                return connection

            def __exit__(self, *exc):
                return context.__exit__(*exc)

        return Traced()

    storage.connect = traced
    start, end = window(30)
    for page, (function, _) in names.items():
        statements.clear()
        function(start, end, HIDE_TEST)
        print(f"==== {page}")
        with original(storage.game_path(game_id)) as connection:
            for statement in dict.fromkeys(statements):
                text = statement.strip()
                if not text.upper().startswith(("SELECT", "WITH", "CREATE TEMP")):
                    continue
                if text.upper().startswith("CREATE TEMP"):
                    text = text[text.upper().index(" AS ") + 4 :]
                try:
                    plan = connection.execute(f"EXPLAIN QUERY PLAN {text}").fetchall()
                except Exception as error:
                    print(f"  (no plan: {error})")
                    continue
                print("  " + " ".join(text.split())[:160])
                for row in plan:
                    print(f"      {row['detail']}")


def command_compare(options):
    os.environ["AVN_ANALYTICS_READ_MODE"] = options.mode
    from parity import PRODUCTION, REFERENCE, compare, snapshot

    directory = checked(options.dir)
    storage = storage_for(directory, read_cache_seconds=60)
    game_id = game_of(storage)
    began = time.perf_counter()
    expected = snapshot(storage, game_id, REFERENCE, full=False)
    middle = time.perf_counter()
    actual = snapshot(storage, game_id, PRODUCTION, full=False)
    done = time.perf_counter()
    problems = compare(expected, actual)
    print(
        f"{len(expected)} answers; reference {middle - began:.0f} s, current {done - middle:.0f} s;"
        f" {len(problems)} differ"
    )
    for problem in problems[:40]:
        print("  " + problem)
    sys.exit(1 if problems else 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    generate_parser = commands.add_parser("generate")
    generate_parser.add_argument("--events", type=int, required=True)
    generate_parser.add_argument("--dir", required=True)
    generate_parser.add_argument("--seed", type=int, default=1)
    generate_parser.add_argument("--days", type=int, default=120)
    generate_parser.add_argument(
        "--shape",
        choices=("classic", "sdk", "players"),
        default="classic",
        help="classic: tests/synthetic.py; sdk: today's plugin events (tests/synthetic_sdk.py); "
        "players: sdk plus first_open and purchases, for the player readers",
    )
    for name in (
        "measure",
        "ingest",
        "facts",
        "summaries",
        "plans",
        "compare",
        "_load",
        "_one",
        "_http",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("--dir", required=True)
        sub.add_argument("--mode", default=os.environ.get("AVN_ANALYTICS_READ_MODE", "legacy"))
        sub.add_argument("--json")
        sub.add_argument("--runs", type=int, default=3)
        sub.add_argument("--ranges", nargs="+", type=int, default=RANGES)
        sub.add_argument("--pages", default="")
        sub.add_argument("--seconds", type=int, default=20)
        sub.add_argument("--page")
        sub.add_argument("--days", type=int, default=30)
        sub.add_argument("--filter", default="default")
        sub.add_argument("--cold", action="store_true")
    options = parser.parse_args()
    handlers = {
        "generate": command_generate,
        "measure": command_measure,
        "summaries": command_summaries,
        "ingest": command_ingest,
        "facts": command_facts,
        "plans": command_plans,
        "compare": command_compare,
        "_load": command_dashboard_load,
        "_one": command_one,
        "_http": command_http,
    }
    handlers[options.command](options)


if __name__ == "__main__":
    main()
