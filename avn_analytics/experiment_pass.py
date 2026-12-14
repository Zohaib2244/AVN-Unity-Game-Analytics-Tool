"""Paced background work in the admin process, which owns published config records."""

import asyncio
import logging

from . import audiences, features, materialize
from .ch.records import game_lock

logger = logging.getLogger("avn_analytics.experiments")
TURN_SECONDS = 5


def turn(storage, after):
    if materialize.current_control(storage)["desired"] != "running":
        return after
    games = sorted(
        game["id"] for game in storage.list_games() if features.enabled(storage, game["id"])
    )
    if not games:
        return ""
    game_id = next((game_id for game_id in games if game_id > after), games[0])
    try:
        with game_lock(game_id):
            if features.enabled(storage, game_id):
                audiences.refresh_step(storage, game_id)
    except Exception:
        logger.exception("Could not refresh experiments for game %s", game_id)
    return game_id


async def run(storage, stop):
    after = ""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), TURN_SECONDS)
        except TimeoutError:
            try:
                after = await asyncio.to_thread(turn, storage, after)
            except Exception:
                logger.exception("Could not schedule the experiments pass")
