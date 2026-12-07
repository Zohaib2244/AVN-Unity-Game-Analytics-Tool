"""Dictionary, Event setup, Discovery and import inputs from ClickHouse events.

Definitions and drafts remain app records. Event totals and typed parameters are grouped SQL;
Event setup examines the same bounded recent sample as SQLite.
"""

import json
from collections import defaultdict
from functools import partial

from ... import dictionary_import, events, insights
from ..filters import Binder
from . import exact, rows, time_text
from .events_page import PAIRS, observed_params


def _totals(clickhouse, game_id, version=""):
    b = Binder()
    where = f"events.game_id = {b.game(game_id)}"
    if version:
        where += f" AND events.app_version = {b.text(version)}"
    return rows(
        clickhouse,
        f"""SELECT name, count() AS events,
        min(server_time) AS first_server, max(server_time) AS last_server,
        max(client_time) AS last_client FROM events WHERE {where} GROUP BY name ORDER BY name""",
        b.values,
    )


def _parameters(clickhouse, game_id, version=""):
    b = Binder()
    where = f"events.game_id = {b.game(game_id)}"
    if version:
        where += f" AND events.app_version = {b.text(version)}"
    # Separate integer and real groups to preserve json_each's type ordering and examples.
    number = "toFloat64OrZero(kv.2)"
    return rows(
        clickhouse,
        f"""SELECT name, kv.1 AS key,
        multiIf(startsWith(kv.2, '\"'), 'text', match(kv.2, '^-?[0-9]+$'), 'integer',
                match(kv.2, '^-?[0-9]'), 'real', '') AS type,
        count() AS count, min(if(type = 'text', JSONExtractString(kv.2), '')) AS low_text,
        max(if(type = 'text', JSONExtractString(kv.2), '')) AS high_text,
        min({number}) AS low_number, max({number}) AS high_number
        FROM events ARRAY JOIN {PAIRS} AS kv WHERE {where}
        GROUP BY name, key, type ORDER BY name, key, type""",
        b.values,
    )


def discovery(clickhouse, storage, game_id):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    observed = {
        row["name"]: {
            "name": row["name"],
            "count": row["events"],
            "first_seen": time_text(row["first_server"]),
            "last_seen": time_text(row["last_server"]),
            "params": {},
        }
        for row in _totals(clickhouse, game_id)
    }
    for row in _parameters(clickhouse, game_id):
        if row["key"] in insights.HIDDEN_PARAMS or row["type"] not in insights.PARAM_TYPES:
            continue
        item = observed[row["name"]]["params"].setdefault(
            row["key"], {"key": row["key"], "count": 0, "types": [], "examples": []}
        )
        item["count"] += row["count"]
        kind = insights.PARAM_TYPES[row["type"]]
        if kind not in item["types"]:
            item["types"].append(kind)
        for edge in ("low", "high"):
            value = row[f"{edge}_text"] if row["type"] == "text" else row[f"{edge}_number"]
            if row["type"] == "integer":
                value = int(value)
            text = str(value)[:60]
            if len(item["examples"]) < 3 and text not in item["examples"]:
                item["examples"].append(text)
    return insights.discovery_answer(storage.get_dictionary(game_id), observed)


def state(clickhouse, storage, game_id):
    return {
        "definitions": storage.get_dictionary(game_id),
        "drafts": storage.get_drafts(game_id),
        "ever": {
            row["name"]: {"events": row["events"], "last_seen": time_text(row["last_server"])}
            for row in _totals(exact(clickhouse), game_id)
        },
        "params": observed_params(exact(clickhouse), game_id),
    }


def prepare(clickhouse, storage, game_id, options):
    return dictionary_import.prepare(
        storage, game_id, options, state_loader=partial(state, clickhouse)
    )


def run(clickhouse, storage, game_id, request, actor):
    return dictionary_import.run(
        storage, game_id, request, actor, state_loader=partial(state, clickhouse)
    )


def _recent(clickhouse, game_id, version="", event=None, limit=events.MAPPING_SCAN):
    b = Binder()
    where = f"events.game_id = {b.game(game_id)}"
    if version:
        where += f" AND events.app_version = {b.text(version)}"
    if event is not None:
        where += f" AND events.name = {b.text(event)}"
    return [
        {
            "name": row["name"],
            "player": row["player"],
            "app_version": envelope.get("app_version"),
            "params": json.dumps(envelope.get("params") or {}),
        }
        for row in rows(
            exact(clickhouse),
            f"""SELECT name, player, raw FROM events WHERE {where}
            ORDER BY client_time DESC, event_id LIMIT {int(limit)}""",
            b.values,
        )
        for envelope in [json.loads(row["raw"])]
    ]


def mappings(clickhouse, storage, game_id, app_version="", detail=True, verdict=False):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    versions = (
        [
            row[0]
            for row in clickhouse.read(
                f"SELECT DISTINCT nullIf(app_version, '') FROM events WHERE game_id = {b.game(game_id)} "
                "AND app_version != ''",
                b.values,
            ).result_rows
        ]
        if detail
        else []
    )
    observed = (
        {
            r["name"]: {
                "name": r["name"],
                "events": r["events"],
                "last_seen": time_text(r["last_client"]),
            }
            for r in _totals(clickhouse, game_id, app_version)
        }
        if detail
        else {}
    )
    params, examples = defaultdict(dict), defaultdict(lambda: defaultdict(list))
    if detail:
        for r in _parameters(clickhouse, game_id, app_version):
            if r["key"] in insights.HIDDEN_PARAMS or r["type"] not in insights.PARAM_TYPES:
                continue
            item = params[r["name"]].setdefault(r["key"], {"count": 0, "types": []})
            item["count"] += r["count"]
            kind = insights.PARAM_TYPES[r["type"]]
            if kind not in item["types"]:
                item["types"].append(kind)
    recent = _recent(clickhouse, game_id, app_version)
    if detail:
        # Only the recent sample supplies examples; cap each parameter at six as SQLite does.
        from collections import Counter

        counts = Counter(
            (r["name"], k, v)
            for r in recent
            for k, v in json.loads(r["params"]).items()
            if k not in insights.HIDDEN_PARAMS
            and isinstance(v, str | int | float)
            and not isinstance(v, bool)
        )
        ordered = sorted(
            counts.items(),
            key=lambda pair: (
                -pair[1],
                pair[0][0],
                pair[0][1],
                isinstance(pair[0][2], str),
                pair[0][2],
            ),
        )
        for (name, key, value), _ in ordered[:4000]:
            if len(examples[name][key]) < 6:
                examples[name][key].append(str(value)[:60])
    return events.mappings_answer(
        storage,
        game_id,
        app_version,
        storage.get_dictionary(game_id),
        versions,
        observed,
        params,
        examples,
        recent,
        detail,
        verdict,
    )


def preview(clickhouse, storage, game_id, event, rule):
    storage.get_game(game_id)
    rule = events.CanonicalMapping.model_validate(rule).model_dump()
    recent = _recent(clickhouse, game_id, rule["app_version"], event, events.PREVIEW_SCAN)
    return events.preview_answer(storage, game_id, event, rule, recent)
