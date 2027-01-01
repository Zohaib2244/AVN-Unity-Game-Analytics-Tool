"""The test queue: drafts a lead lined up, started one by one by the background pass.

The order is one record (`rc_settings`, key `experiment_queue`), so every change to it is a single
write. A queued test stays a draft until it starts. Three rules keep the queue honest:

- A test starts only when fewer than `tests_at_once` tests are running or paused (a finishing one
  takes no new players and does not count), and it passes
  every check a person's start would. One that can't start yet is passed over, with the reason
  shown, so it never holds up the ones behind it.
- A test never starts while another undecided test changes the same variable: shipping that one
  later would move the values this one is compared with.
- A running test with an answer ends when that lets the next one start. Its players go back to the
  current values and it waits for a decision. Nothing is ever shipped by the queue.
"""

import json
import logging
from datetime import UTC, datetime

from fastapi import HTTPException

from . import experiments, remote_config
from .ch.records import game_lock
from .models import timestamp
from .remote_config import audit

logger = logging.getLogger(__name__)

KEY = "experiment_queue"
MAX_QUEUE = 50
ANSWERED = ("winner", "control_wins", "inconclusive")


def _saved(storage, game_id):
    row = storage.records.one("rc_settings", game_id=str(game_id), key=KEY)
    return json.loads(row["value"]) if row else []


def _save(storage, game_id, items):
    remote_config._write_setting(storage, game_id, KEY, items)


def _waiting(storage, game_id, rows=None):
    """The queue in order, as (queue entry, test row). Only drafts can wait."""
    items = _saved(storage, game_id)
    if not items:
        return []
    rows = experiments._rows(storage, game_id) if rows is None else rows
    drafts = {row["id"]: row for row in rows if row["status"] == "draft"}
    return [(item, drafts[item["id"]]) for item in items if item["id"] in drafts]


def holds(storage, game_id, experiment_id):
    return any(item["id"] == experiment_id for item in _saved(storage, game_id))


def audience_names(storage, game_id):
    """{audience id: names of queued tests}: changing one changes a test that starts by itself."""
    found = {}
    for _, row in _waiting(storage, game_id):
        if audience_id := json.loads(row["definition"]).get("audience_id"):
            found.setdefault(audience_id, []).append(row["name"])
    return found


# ---- changing the queue


def add(storage, game_id, experiment_id, actor, note=""):
    """Put a draft at the end of the queue."""
    game_id = str(game_id)
    with game_lock(game_id):
        row = experiments.get(storage, game_id, experiment_id)
        if row["status"] != "draft":
            raise HTTPException(409, "Only a draft can wait in the queue; this test has started")
        items = [item for item, _ in _waiting(storage, game_id)]
        if any(item["id"] == experiment_id for item in items):
            raise HTTPException(409, "This test is already in the queue")
        if len(items) >= MAX_QUEUE:
            raise HTTPException(409, f"The queue holds at most {MAX_QUEUE} tests")
        _save(
            storage, game_id, [*items, {"id": experiment_id, "by": actor, "added_at": timestamp()}]
        )
        audit(
            storage,
            game_id,
            actor,
            "person",
            "experiment.queue",
            experiment_id,
            None,
            {"position": len(items) + 1},
            note,
        )
        return state(storage, game_id)


def remove(storage, game_id, experiment_id, actor):
    """Take a test out of the queue. It stays a draft."""
    game_id = str(game_id)
    with game_lock(game_id):
        if not holds(storage, game_id, experiment_id):
            raise HTTPException(404, "This test isn't in the queue")
        drop(storage, game_id, experiment_id)
        audit(storage, game_id, actor, "person", "experiment.unqueue", experiment_id)
        return state(storage, game_id)


def drop(storage, game_id, experiment_id):
    """Forget a test that started or was deleted. Under the game's lock."""
    items = _saved(storage, game_id)
    kept = [item for item in items if item["id"] != experiment_id]
    if len(kept) != len(items):
        _save(storage, game_id, kept)


def reorder(storage, game_id, ids, actor):
    """Save a new order of exactly the tests that are waiting now."""
    game_id = str(game_id)
    with game_lock(game_id):
        items = {item["id"]: item for item, _ in _waiting(storage, game_id)}
        before = list(items)
        if len(ids) != len(items) or set(ids) != set(items):
            raise HTTPException(409, "The queue changed. Check the order again.")
        if ids != before:
            _save(storage, game_id, [items[key] for key in ids])
            audit(storage, game_id, actor, "person", "experiment.order", "", before, ids)
        return state(storage, game_id)


# ---- what can start


class _Game:
    """What the checks of every queued test share, read once."""

    def __init__(self, storage, game_id):
        self.storage = storage
        self.game_id = game_id
        self.settings = remote_config.settings(storage, game_id)
        self.rows = experiments._rows(storage, game_id)
        self.active = experiments._holding(self.rows)
        self.waiting = _waiting(storage, game_id, self.rows)
        self.ready = experiments.Ready(storage, game_id) if self.waiting else None

    @property
    def on(self):
        return self.settings["queue_on"] and not self.settings["kill"]

    @property
    def full(self):
        return len(self.active) >= self.settings["tests_at_once"]

    def blocker(self, row):
        """Why this test can't start even with a free place, or None."""
        if other := undecided_on_same(self.rows, row):
            if other["status"] == "ended":
                return f"Decide “{other['name']}” first: same variable."
            return f"After “{other['name']}” has ended and is decided: same variable."
        try:
            self.ready.check(row)
        except HTTPException as error:
            return str(error.detail)
        return None

    def next(self, skip=()):
        for item, row in self.waiting:
            if row["id"] not in skip and self.blocker(row) is None:
                return item, row
        return None


def undecided_on_same(rows, row):
    """A running, paused or undecided test that changes a variable this one changes, or None."""
    keys = _keys(row)
    for other in rows:
        if (
            other["id"] != row["id"]
            and other["status"] in (*experiments.ACTIVE, "ended")
            and keys & _keys(other)
        ):
            return other
    return None


def _keys(row):
    return {
        key for variant in json.loads(row["definition"])["variants"] for key in variant["values"]
    }


def state(storage, game_id):
    """The queue as the Tests page shows it."""
    game = _Game(storage, str(game_id))
    return {
        "on": game.settings["queue_on"],
        "config_paused": bool(game.settings["kill"]),  # the kill switch holds the queue too
        "at_once": game.settings["tests_at_once"],
        "items": [
            {
                "id": row["id"],
                "added_by": item["by"],
                "added_at": item["added_at"],
                "reason": game.blocker(row),
            }
            for item, row in game.waiting
        ],
    }


def place(storage, game_id, experiment_id):
    """Where one test stands in the queue and what holds it back, or None."""
    if not holds(storage, game_id, experiment_id):
        return None
    queue = state(storage, game_id)
    for position, item in enumerate(queue["items"], 1):
        if item["id"] == experiment_id:
            return {
                "position": position,
                "reason": item["reason"],
                "on": queue["on"],
                "config_paused": queue["config_paused"],
            }
    return None


def plan(storage, game_id, now=None):
    """About when each queued test starts and how long it runs, in days. A test that traffic
    can't be estimated for counts as its longest allowed length (`most`). One that changes the
    same variable as a test before it waits for that one's decision (`after`), which has no date."""
    game_id = str(game_id)
    now = now or datetime.now(UTC)
    game = _Game(storage, game_id)
    places = game.settings["tests_at_once"]
    plans = {}

    def length(row, ran=0):
        definition = json.loads(row["definition"])
        share = definition["share_percent"]
        if not ran and row["status"] == "draft":
            share = min(share, 100 / places)
        days = experiments._days_left(storage, game_id, row, now, plans)(share)
        longest = max(0, definition["max_days"] - ran)
        if days is None or days > longest:
            return longest, True
        return max(days, definition["min_days"] - ran, 0), False

    left = sorted(
        length(row, experiments._days_running(experiments._row(row), now)) for row in game.active
    )
    # With more tests running than places, the first to finish leave no free place.
    free = [(0, False)] * (places - len(left)) + left[max(0, len(left) - places) :]
    items = []
    earlier = []
    for _, row in game.waiting:
        days, most = length(row)
        starts = None
        after = next((name for name, keys in earlier if keys & _keys(row)), None)
        earlier.append((row["name"], _keys(row)))
        if game.on and after is None and game.blocker(row) is None:
            free.sort()
            begins, unsure = free.pop(0)
            starts = {"days": begins, "most": unsure}
            free.append((begins + days, unsure or most))
        items.append(
            {"id": row["id"], "days": days, "most": most, "starts_in": starts, "after": after}
        )
    return {"items": items}


# ---- the background pass


def makes_room(storage, game_id, row, result):
    """Should this running test, which just got `result`, end so the next one can start?"""
    if result.get("state") not in ANSWERED or not _saved(storage, game_id):
        return False
    game = _Game(storage, str(game_id))
    return game.on and game.full and game.next() is not None


def step(storage, game_id, now=None):
    """Start queued tests while there are free places. Under the game's lock."""
    if not _saved(storage, game_id):
        return False
    started = False
    failed = set()
    while True:
        game = _Game(storage, game_id)
        if not game.on or game.full:
            return started
        found = game.next(failed)
        if found is None:
            return started
        item, row = found
        try:
            experiments.start(
                storage,
                game_id,
                row["id"],
                item["by"],
                now,
                note="Started from the queue",
                split=experiments._split_for(game.active, row),
                via="system",
            )
            started = True
        except HTTPException:
            # It passed the same checks a moment ago: try the next one, and this one next time.
            logger.exception("Could not start queued test %s", row["id"])
            failed.add(row["id"])


def start_or_add(storage, game_id, experiment_id, actor, note=""):
    """An approved test starts when there is a place for it, or joins the queue."""
    game_id = str(game_id)
    with game_lock(game_id):
        if holds(storage, game_id, experiment_id):
            return {"queued": True, "warnings": []}
        row = experiments.get(storage, game_id, experiment_id)
        game = _Game(storage, game_id)
        busy = game.full or experiments._split_for(game.active, row) is not None
        if row["status"] == "draft" and busy:
            experiments.Ready(storage, game_id).check(row)
            add(storage, game_id, experiment_id, actor, note)
            return {"queued": True, "warnings": []}
        result = experiments.start(storage, game_id, experiment_id, actor, note=note)
        return {"queued": False, "warnings": result["warnings"]}
