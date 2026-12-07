"""Early behaviour comparisons: classify each player's ordered history inside ClickHouse.

Only grouped counts and at most 50 examples per result reach Python. Population filters apply
at first observation; follow-up retains environment filters only, as on the Levels page.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta

from ... import player_groups as old
from ...models import timestamp
from .. import levels
from ..filters import JSON_NUMBER, Binder, Scope, has, micros, param, segment_sql, step_sql
from . import exact, rows
from .players_chips import apply_filters, resolved


def compare(clickhouse, storage, game_id, start, end, query, now=None):
    storage.get_game(game_id)
    now = now or datetime.now(UTC)
    cutoff = timestamp(now)
    followup = timestamp(
        min(now, datetime.fromisoformat(end) + timedelta(hours=query["outcome"]["window_hours"]))
    )
    clickhouse = exact(clickhouse)
    b = Binder()
    filters = apply_filters(clickhouse, storage, game_id, query["filters"])
    selected = Scope(b, game_id, start, min(end, cutoff), filters)
    env = {k: filters[k] for k in ("environments", "exclude_environments") if k in filters}
    history = Scope(b, game_id, end=cutoff, filters=env)
    recent = Scope(b, game_id, start, followup, env)
    candidates = f"""SELECT DISTINCT events.player AS player FROM {selected.from_sql}
                    WHERE {selected.where} AND events.player != '' """
    firsts = f"""SELECT events.player AS player,min(events.client_time) AS first_time
               FROM {history.from_sql} WHERE {history.where} AND events.player IN ({candidates})
               GROUP BY player"""
    earlier = rows(
        clickhouse,
        f"""SELECT count() AS n FROM ({firsts})
                         WHERE first_time<{b.time(start)}""",
        b.values,
    )[0]["n"]
    candidate_count = rows(clickhouse, f"SELECT count() AS n FROM ({candidates})", b.values)[0]["n"]
    behavior, outcome = query["behavior"], query["outcome"]
    saved = behavior["kind"] == "saved_groups"
    labels = old._labels(behavior)
    saved_labels = {
        "a": labels[0],
        "b": labels[1],
        "missing": "Neither saved group",
        "overlap": "In both saved groups · outside A/B",
    }
    memberships = []
    for key in ("group_a", "group_b"):
        conditions = resolved(clickhouse, storage, game_id, behavior[key]["chips"]) if saved else []
        memberships.append(" AND ".join(segment_sql(b, game_id, c) for c in conditions) or "1")
    moment = levels.moment_sql(
        b,
        storage.get_dictionary(game_id),
        levels.name_verbs(levels.event_names(clickhouse, game_id)),
    )
    exclusion = " OR ".join(step_sql(b, r) for r in query["exclude_events"]) or "0"
    behavior_match = step_sql(b, behavior["event"]) if behavior.get("event") else "0"
    value_key = behavior.get("parameter") or "__unused__"
    # numeric_value accepts finite JSON-number text, with whitespace around it.
    text = param(b, value_key)
    number = (
        f"if(match(trimBoth({text}), {b.text(JSON_NUMBER)}), "
        f"toFloat64OrNull(trimBoth({text})), NULL)"
    )
    outcome_match = (
        step_sql(b, outcome["event"])
        if outcome["kind"] == "event"
        else f"moment.1 IN ('started','restarted') AND moment.2={b.integer(outcome['level'])}"
    )
    # A tuple preserves NULL fields inside groupArray. Its positions are stable below:
    # time, event ID, selected, moment, excluded, behaviour match, has value, text, number, outcome.
    raw = f"""SELECT events.player AS player,toUnixTimestamp64Micro(events.client_time) AS t,
                   events.event_id AS eid,({selected.where}) AS selected,{moment} AS moment,
                   ({exclusion}) AS excluded,({behavior_match}) AS matched,
                   {has(b, value_key)} AS has_value,{text} AS text_value,{number} AS number_value,
                   ({outcome_match}) AS outcome,
                   ({memberships[0]}) AS saved_a, ({memberships[1]}) AS saved_b
            FROM {recent.from_sql} WHERE {recent.where}
              AND events.player IN (SELECT player FROM ({firsts}) WHERE
                first_time>={b.time(start)})"""
    stream = f"""SELECT player,arraySort(groupArray((t,eid,selected,moment,excluded,matched,
                            has_value,text_value,number_value,outcome,saved_a,saved_b))) AS stream
                FROM ({raw}) GROUP BY player"""
    duration = b.integer(outcome["window_hours"] * 3600 * 1_000_000)
    entry_level = query["entry_level"]
    valid_entry = (
        "1"
        if entry_level is None
        else f"entry.4.1 IN ('started','restarted') AND entry.4.2={b.integer(entry_level)}"
    )
    excluded_player = f"player IN {b.texts(query['exclude_players'])}"
    basic = f"""WITH stream[1].1 AS t0,t0+{duration} AS deadline,
                  arrayFilter(x->x.1<=deadline,stream) AS ev,
                  arrayFirst(x->x.4.1!='',ev) AS entry,
                  if(entry.4.1!='',entry.1,t0) AS baseline_end,
                  arrayExists(x->x.5 AND x.1<=baseline_end,ev) AS excluded_event,
                  multiIf(NOT stream[1].3,'baseline_filters', {excluded_player},'excluded_player',
                          excluded_event,'excluded_event',
                          entry.4.1!='' AND NOT ({valid_entry}),'advanced_save',
                          deadline>{b.integer(micros(now))},'pending',
                          {int(entry_level is not None)} AND entry.4.1='','no_entry','') AS reason
               SELECT *,t0,deadline,ev,entry,reason FROM ({stream})"""
    if saved:
        which = (
            "multiIf(stream[1].11 AND stream[1].12, 'overlap', "
            "stream[1].11, 'a', stream[1].12, 'b', 'missing')"
        )
        value = (
            f"multiIf({which}='a', {b.text(labels[0])}, {which}='b', {b.text(labels[1])}, "
            f"{which}='overlap', {b.text(saved_labels['overlap'])}, "
            f"{b.text(saved_labels['missing'])})"
        )
        measurement = (
            f"SELECT *, '' AS missing, {which} AS saved_group, "
            f"{value} AS value, t0 AS grouped_at FROM ({basic})"
        )
    elif behavior["kind"] == "level_duration":
        target = b.integer(behavior["level"])
        complete = f"arrayFirstIndex(x->x.4.1='completed' AND x.4.2={target},ev)"
        started = f"arrayFirstIndex(x->x.4.1 IN ('started','restarted') AND x.4.2={target},ev)"
        measurement = f"""WITH {complete} AS c,{started} AS s,
                  if(c=0,'no_recorded_completion',if(s=0 OR s>c,'completion_without_start',
                '')) AS missing,
                  if(missing='',(ev[c].1/1e6-ev[s].1/1e6),NULL) AS value,
                  ev[c].1 AS grouped_at
               SELECT *,missing,value,grouped_at FROM ({basic})"""
    else:
        until = f"least(deadline,t0+{b.integer(behavior['window_minutes'] * 60 * 1e6)})"
        matches = f"arrayFilter(x->x.1<={until} AND x.6,ev)"
        if behavior["kind"] == "event_count":
            measurement = f"""SELECT *,'' AS missing,toNullable(toFloat64(length({matches})))
                AS value,
                                    {until} AS grouped_at FROM ({basic})"""
        else:
            equals = behavior["comparison"] == "equals"
            missing = (
                "if(idx=0,'no_recorded_parameter','')"
                if equals
                else "multiIf(idx=0,'no_recorded_parameter',isNull(p.9),'non_numeric_value','')"
            )
            value = "if(idx=0,NULL,p.8)" if equals else "p.9"
            measurement = f"""WITH {matches} AS matched,arrayFirstIndex(x->x.7,matched) AS idx,
                                matched[idx] AS p,{missing} AS missing,{value} AS value,p.1
                AS grouped_at
                            SELECT *,missing,value,grouped_at FROM ({basic})"""
    if saved:
        classified = (
            "SELECT *, 0 AS before_group, saved_group AS group_id, "
            f"arrayExists(x->x.10,ev) AS reached FROM ({measurement})"
        )
    else:
        split = (
            f"value={b.text(behavior['value'])}"
            if behavior["kind"] == "parameter" and behavior["comparison"] == "equals"
            else f"value<={b.number(behavior['split'])}"
        )
        classified = f"""WITH arrayFilter(x->x.10,ev) AS outcomes,
                             missing='' AND arrayExists(x->x.1<=grouped_at,outcomes)
                                AS before_group,
                             if(missing!='','missing',if({split},'a','b')) AS group_id,
                             arrayExists(x->missing!='' OR x.1>grouped_at,outcomes) AS reached
                        SELECT *,before_group,group_id,reached FROM ({measurement})"""
    found = rows(
        clickhouse,
        f"""SELECT reason,missing,before_group,group_id,count() AS players,
                            countIf(reached) AS reached_total,
                            arraySlice(arraySort(groupArray((player,reached,value))),1,50) AS
                examples
                      FROM ({classified}) GROUP BY reason,missing,before_group,group_id""",
        b.values,
    )
    minimum = storage.analytics_thresholds(game_id)["levels_min_players"]
    groups = {
        k: {"id": k, "label": label, "players": 0, "reached": 0, "examples": []}
        for k, label in [("a", labels[0]), ("b", labels[1]), ("missing", "No recorded behavior")]
    }
    if saved:
        groups["missing"]["label"] = saved_labels["missing"]
        groups["overlap"] = {
            "id": "overlap",
            "label": saved_labels["overlap"],
            "players": 0,
            "reached": 0,
            "examples": [],
        }
    counts = {
        "candidates": candidate_count,
        "eligible": 0,
        "pending": 0,
        "excluded": 0,
        "outcome_before_group": 0,
    }
    exclusions, missing = Counter({"earlier_history": earlier}), Counter()
    for row in found:
        n = row["players"]
        if row["reason"] == "pending":
            counts["pending"] += n
        elif row["reason"]:
            exclusions[row["reason"]] += n
        else:
            counts["eligible"] += n
            if row["before_group"]:
                counts["outcome_before_group"] += n
                continue
            if row["missing"]:
                missing[row["missing"]] += n
            g = groups[row["group_id"]]
            g["players"] += n
            g["reached"] += row["reached_total"]
            g["examples"] += [
                {"player": p, "reached": bool(reached), "value": value}
                for p, reached, value in row["examples"]
            ]
    counts["excluded"] = sum(exclusions.values())
    for g in groups.values():
        g["examples"] = sorted(g["examples"], key=lambda v: v["player"])[:50]
        interval = old.wilson(g["reached"], g["players"])
        g.update(
            rate=round(100 * g["reached"] / g["players"], 2) if g["players"] else None,
            interval=[round(v * 100, 2) for v in interval] if interval else None,
            low_sample=g["players"] < minimum,
        )
    return {
        "definition": query,
        "as_of": cutoff,
        "counts": counts,
        "exclusions": [
            {"reason": k, "label": old.REASONS[k], "players": v} for k, v in exclusions.items() if v
        ],
        "missing_reasons": dict(missing),
        "groups": list(groups.values()),
        "difference": old.difference(groups["a"], groups["b"]),
        "minimum_players": minimum,
        "interval_method": "Wilson 95% score intervals",
    }
