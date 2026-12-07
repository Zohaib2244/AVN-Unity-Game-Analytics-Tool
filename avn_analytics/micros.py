"""Event times as integer microseconds since the epoch (how ClickHouse rows reach the shared
Python folds: Levels, journeys, level exits) and the text models.timestamp() writes."""

from datetime import UTC, datetime, timedelta

FIRST_US = -62_135_596_800_000_000  # 0001-01-01T00:00:00.000000+00:00
LAST_US = 253_402_300_799_999_999  # 9999-12-31T23:59:59.999999+00:00
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def seconds_of_us(value):
    """The seconds since the epoch of integer microseconds, step by step (floor seconds and
    fraction, whole seconds within the minute, milliseconds rounded half up from a double), so
    the Levels times match the pages' own seconds to the millisecond."""
    seconds, fraction = divmod(value, 1_000_000)
    minute_second = seconds % 60
    milliseconds = int((minute_second + min(fraction / 1000000.0, 0.999)) * 1000 + 0.5)
    return ((seconds - minute_second) * 1000 + milliseconds) / 1000.0


def text_of_us(value):
    """The text models.timestamp() writes for these microseconds."""
    return (EPOCH + timedelta(microseconds=value)).isoformat(timespec="microseconds")


def us_of_text(value):
    """The microseconds of a time written by models.timestamp(), else None."""
    if not isinstance(value, str) or len(value) != 32:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.utcoffset() != timedelta(0):
        return None
    delta = moment - EPOCH
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return micros if text_of_us(micros) == value else None


def bound_us(value):
    """A range bound in microseconds: the smallest stored microseconds whose text is
    at least `value`, so `us >= bound_us(v)` keeps exactly the times whose text is `>= v`
    keeps (and `<` likewise), whatever text `v` is. Above every time: LAST_US + 1."""
    if not isinstance(value, str):
        raise TypeError(f"a time bound must be text, not {type(value).__name__}")
    exact = us_of_text(value)
    if exact is not None:
        return exact
    low, high = FIRST_US, LAST_US + 1
    while low < high:  # text order is time order for these times: search it
        middle = (low + high) // 2
        if text_of_us(middle) >= value:
            high = middle
        else:
            low = middle + 1
    return low


# Fact column -> how it is read from an events row. The trigger and the backfill both use these,
