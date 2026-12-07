"""Fixed receipt times and game IDs for the shared test games (tests/conftest.py `ch_games`).

The frozen answers in tests/golden depend on every stored value, including when each batch was
received and each game's ID. Here a batch is received at RECEIVED (a week after the synthetic
play ends, as if the test games were sent in one go) or, for a batch whose events are newer, one
second after its newest event; plus one microsecond per earlier batch of that game, so its batches
never share a receipt time. A fixture can move `floor` (when its game's batches were sent). A
refused batch is received one microsecond after the last receipt; a game's ID follows from its
bundle ID.
"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from synthetic import ANCHOR

from avn_analytics import models

RECEIVED = ANCHOR + timedelta(days=7, hours=12)
# "Now" for reads that ask the clock (when campaign costs were fetched): a day after every range
# the tests read, the day the answers in tests/golden were recorded.
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


def datetime_at(moment):
    """A datetime class whose now() is `moment`, to put in place of a module's `datetime`."""

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)

    return Fixed


class Clock:
    def __init__(self):
        self.now = ANCHOR
        self.floor = RECEIVED
        self.batches = {}

    def receipt(self, game, batch):
        self.batches[game] = self.batches.get(game, 0) + 1
        newest = max(models.timestamp(event.client_ts) for event in batch.resolved)
        moment = max(self.floor, datetime.fromisoformat(newest) + timedelta(seconds=1))
        self.now = moment + timedelta(microseconds=self.batches[game])

    def tick(self):
        self.now += timedelta(microseconds=1)


@contextmanager
def frozen(clock):
    """models.timestamp() (and everything else that reads models.datetime.now) says clock.now."""

    class Any(type):  # every datetime still passes isinstance(value, models.datetime)
        def __instancecheck__(cls, value):
            return isinstance(value, datetime)

        def __subclasscheck__(cls, kind):
            return issubclass(kind, datetime)

    class Frozen(datetime, metaclass=Any):
        @classmethod
        def now(cls, tz=None):
            moment = clock.now.astimezone(UTC)
            return moment if tz is None else moment.astimezone(tz)

    real = models.datetime
    models.datetime = Frozen
    try:
        yield
    finally:
        models.datetime = real


def game_id(bundle_id):
    return str(uuid5(NAMESPACE_URL, f"avn-test-game:{bundle_id}"))


def fix(storage, modules):
    """Make `storage`'s ingest, refusals and game registration deterministic. `modules` are the
    modules whose uuid4 makes a new game's ID."""
    clock = Clock()
    ingest, rejected, register = storage.ingest, storage.record_rejected, storage.register_game

    def fixed_ingest(game, batch, *args, **kwargs):
        clock.receipt(game, batch)
        with frozen(clock):
            return ingest(game, batch, *args, **kwargs)

    def fixed_rejected(*args, **kwargs):
        clock.tick()
        with frozen(clock):
            return rejected(*args, **kwargs)

    def fixed_register(game, *args, **kwargs):
        made = game_id(game.bundle_id)
        saved = [module.uuid4 for module in modules]
        for module in modules:
            module.uuid4 = lambda made=made: made
        try:
            with frozen(clock):
                return register(game, *args, **kwargs)
        finally:
            for module, real in zip(modules, saved, strict=True):
                module.uuid4 = real

    storage.fixed_clock = clock
    storage.ingest = fixed_ingest
    storage.record_rejected = fixed_rejected
    storage.register_game = fixed_register
    return clock
