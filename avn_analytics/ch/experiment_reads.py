"""ClickHouse event and enrolment reads for experiments."""

from collections import defaultdict

from . import filters, players
from .filters import Binder


def reports(storage, game_id, lower, upper, first_start):
    b = Binder()
    return storage.records.query(
        f"""SELECT events.player AS player, events.params AS params,
                   toUnixTimestamp64Micro(events.client_time) AS client_us
            FROM events FINAL
            WHERE events.game_id = {b.game(game_id)} AND events.player != ''
              AND events.name = 'REMOTE_CONFIG_ANALYSIS'
              AND events.event_date >= toDate({b.time(first_start)})
              AND events.client_time >= {b.time(first_start)}
              AND events.server_time > {b.time(lower)} AND events.server_time <= {b.time(upper)}
              AND events.params['STATE'] IN ('Applied', 'Exposed')
            ORDER BY events.client_time, events.event_id""",
        b.values,
    )


def enrolments(
    storage, game_id, *, player=None, experiment_id=None, identities=None, test_ids=None
):
    b = Binder()
    scope = [f"game_id = {b.game(game_id)}"]
    if player is not None:
        scope.append(f"player = {b.text(player)}")
    if experiment_id is not None:
        scope.append(f"experiment_id = {b.text(experiment_id)}")
    if test_ids is not None:
        scope.append(f"experiment_id IN {b.texts(test_ids)}")
    if identities is not None:
        scope.append(f"player IN {b.texts(identities)}")
    return storage.records.query(
        f"""SELECT player, experiment_id, variant, applied_at, exposed_at
            FROM experiment_enrolments FINAL WHERE {" AND ".join(scope)}""",
        b.values,
    )


def outcomes(storage, game_id, cohorts, now, problem_reasons):
    """Per-player UTC day totals across builds, plus post-assignment diagnostics and slices."""
    by_day = defaultdict(dict)
    levels, failures, launches, groups = {}, set(), {}, {}
    identities = sorted(cohorts)
    for offset in range(0, len(identities), 2000):
        batch = identities[offset : offset + 2000]
        b = Binder()
        data = [(player, cohorts[player]) for player in batch]
        cohort = b(data, "Array(Tuple(String, Int64))")
        first_day = min(at for _, at in data) // 86_400_000_000
        start = f"fromUnixTimestamp64Micro({b.integer(first_day * 86_400_000_000)})"
        scope = (
            f"events.game_id = {b.game(game_id)} AND events.player IN {b.texts(batch)} "
            f"AND events.client_time >= {start} AND events.client_time <= {b.time(now)}"
        )
        state = filters.param(b, "STATE")
        reason = filters.param(b, "PREV_EXIT_REASON")
        launch = f"events.name = 'APP_ANALYSIS' AND {state} = 'Launch' AND {reason} != ''"
        ad_revenue = filters.real(b, "REVENUE")
        banner = filters.real(b, "BANNER_REVENUE")
        completed = players.sqlite_integer(filters.param(b, "LEVEL_NUMBER"))
        rows = storage.records.query(
            f"""WITH mapFromArrays(arrayMap(x -> x.1, {cohort}),
                                  arrayMap(x -> x.2, {cohort})) AS starts,
                     toUnixTimestamp64Micro(events.client_time) >= starts[events.player] AS after
                SELECT events.player AS player, toRelativeDayNum(events.event_date)
                       - toRelativeDayNum(toDate('1970-01-01')) AS day,
                       count() AS events_count, countIf(events.name = 'session_start') AS sessions,
                       sumIf(ifNull({ad_revenue}, 0), events.name = 'AD_ANALYSIS'
                             AND {state} = 'Revenue')
                         + sumIf(ifNull({banner}, 0), events.name = 'LEVEL_ANALYSIS') AS revenue,
                       countIf(events.name = 'AD_ANALYSIS' AND {state} = 'Show') AS ads,
                       countIf(events.name = 'IAP_ANALYSIS' AND {state} = 'Purchased') AS purchases,
                       maxIf({completed}, events.name = 'LEVEL_ANALYSIS'
                             AND {state} = 'Completed') AS level,
                       countIf(after AND events.name = 'REMOTE_CONFIG_ANALYSIS'
                               AND {state} IN ('Failed', 'FetchFailed')) AS failed,
                       countIf(after AND {launch}) AS known,
                       countIf(after AND {launch} AND {reason} IN {b.texts(problem_reasons)})
                           AS problems,
                       min((events.client_time, events.event_id, events.platform,
                            coalesce(events.country, ''))) AS first
                FROM events FINAL WHERE {scope}
                GROUP BY player, day ORDER BY player, day""",
            b.values,
        )
        for row in rows:
            player = row["player"]
            day = row["day"]
            if day < cohorts[player] // 86_400_000_000:
                continue
            by_day[player][day] = tuple(
                row[key] for key in ("events_count", "sessions", "revenue", "ads", "purchases")
            )
            levels[player] = max(levels.get(player, 0), row["level"])
            groups.setdefault(player, (row["first"][2] or "unknown", row["first"][3] or "unknown"))
            if row["failed"]:
                failures.add(player)
            if row["known"]:
                bad, known = launches.get(player, (0, 0))
                launches[player] = (bad + row["problems"], known + row["known"])
    return by_day, levels, failures, launches, groups
