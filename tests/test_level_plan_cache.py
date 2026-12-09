"""level_tail.PlanCache: a plan kept for a while, one computation per key at a time."""

import threading

import pytest

from avn_analytics.config import Settings
from avn_analytics.level_tail import PlanCache, Tail


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_a_plan_is_kept_until_it_expires():
    clock = Clock()
    cache = PlanCache(60, clock=clock)
    calls = []

    def compute():
        calls.append(1)
        return Tail(10, 20)

    assert cache.get("a", compute) == Tail(10, 20)
    clock.now += 59
    assert cache.get("a", compute) == Tail(10, 20)
    assert len(calls) == 1
    clock.now += 2
    assert cache.get("a", compute) == Tail(10, 20)
    assert len(calls) == 2


def test_no_plan_is_a_kept_answer_too():
    cache = PlanCache(60)
    calls = []
    assert cache.get("small game", lambda: calls.append(1)) is None
    assert cache.get("small game", lambda: calls.append(1)) is None
    assert len(calls) == 1


def test_keys_do_not_share_plans():
    cache = PlanCache(60)
    assert cache.get(("game 1", "all"), lambda: Tail(1, 10)) == Tail(1, 10)
    assert cache.get(("game 2", "all"), lambda: Tail(2, 20)) == Tail(2, 20)
    assert cache.get(("game 1", "other filters"), lambda: None) is None
    assert cache.get(("game 1", "all"), lambda: pytest.fail("kept")) == Tail(1, 10)


def test_the_least_recently_used_plan_goes_first():
    cache = PlanCache(60, entries=2)
    cache.get("a", lambda: Tail(1, 10))
    cache.get("b", lambda: Tail(2, 10))
    cache.get("a", lambda: pytest.fail("kept"))  # a is now the newer
    cache.get("c", lambda: Tail(3, 10))  # evicts b
    cache.get("a", lambda: pytest.fail("kept"))
    assert cache.get("b", lambda: Tail(4, 10)) == Tail(4, 10)


@pytest.mark.parametrize("seconds", [0, 60])
def test_readers_that_ask_at_once_share_one_computation(seconds):
    cache = PlanCache(seconds)
    started, release = threading.Event(), threading.Event()
    calls, answers = [], []

    def compute():
        calls.append(1)
        started.set()
        assert release.wait(10)
        return Tail(5, 10)

    def ask():
        answers.append(cache.get("page", compute))

    first = threading.Thread(target=ask)
    first.start()
    assert started.wait(10)
    others = [threading.Thread(target=ask) for _ in range(3)]
    for thread in others:
        thread.start()
    release.set()
    for thread in [first, *others]:
        thread.join(10)
    assert len(calls) == 1
    assert answers == [Tail(5, 10)] * 4


def test_a_failed_computation_is_not_kept_and_the_next_reader_tries_again():
    cache = PlanCache(60)

    def broken():
        raise RuntimeError("the query was stopped")

    with pytest.raises(RuntimeError):
        cache.get("page", broken)
    assert cache.get("page", lambda: Tail(1, 10)) == Tail(1, 10)


def test_a_waiter_whose_leader_failed_computes_for_itself():
    cache = PlanCache(60)
    started, release = threading.Event(), threading.Event()
    outcome = []

    def failing():
        started.set()
        assert release.wait(10)
        raise RuntimeError("stopped")

    def lead():
        try:
            cache.get("page", failing)
        except RuntimeError:
            outcome.append("leader failed")

    def wait():
        outcome.append(cache.get("page", lambda: Tail(7, 10)))

    leader = threading.Thread(target=lead)
    leader.start()
    assert started.wait(10)
    waiter = threading.Thread(target=wait)
    waiter.start()
    release.set()
    leader.join(10)
    waiter.join(10)
    assert sorted(map(str, outcome)) == sorted(["leader failed", str(Tail(7, 10))])


def test_the_setting_is_bounded_and_defaults_to_half_an_hour(tmp_path):
    assert Settings(data_dir=tmp_path).level_plan_seconds == 1800
    assert Settings(data_dir=tmp_path, level_plan_seconds=0).level_plan_seconds == 0
    with pytest.raises(ValueError, match="AVN_LEVEL_PLAN_SECONDS"):
        Settings(data_dir=tmp_path, level_plan_seconds=86401)
