"""Device specs (`insights/device-specs`, device_specs.for_player) from ClickHouse: the device
model of the player's latest session start that names one, then the same public lookup."""

from ... import device_specs
from ..filters import Binder, has, param


def for_player(clickhouse, storage, game_id, player):
    storage.get_game(game_id)
    b = Binder()
    found = clickhouse.read(
        f"""SELECT {param(b, "device_model")} FROM events
            WHERE events.game_id = {b.game(game_id)} AND events.player = {b.text(player)}
                  AND events.name = 'session_start' AND {has(b, "device_model")}
            ORDER BY events.client_time DESC, events.event_id DESC LIMIT 1""",
        b.values,
    ).result_rows
    return device_specs.specs(found[0][0] if found else None)
