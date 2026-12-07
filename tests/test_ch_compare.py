"""scripts/ch_compare.py runs against real settings and says the ported pages agree."""

import importlib.util
from dataclasses import replace
from pathlib import Path

import pytest

from avn_analytics import costs, session_state
from avn_analytics.config import Settings

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ch_compare.py"


def _script():
    spec = importlib.util.spec_from_file_location("ch_compare", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compare_script_finds_the_pages_agree(ch_games, monkeypatch, capsys):
    clickhouse = ch_games.clickhouse._settings
    settings = replace(
        ch_games.storage.settings,
        clickhouse_url=clickhouse.clickhouse_url,
        clickhouse_password=clickhouse.clickhouse_password,
        clickhouse_read_password=clickhouse.clickhouse_read_password,
        clickhouse_database=clickhouse.clickhouse_database,
        query_seconds=clickhouse.query_seconds,
        query_memory=clickhouse.query_memory,
    )
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(session_state, "clock", session_state.clock)  # the script sets it
    # The script opens SQLite read-only; a server's registry has the campaign-cost tables since
    # the first visit to Acquisition, this test registry only once something asked for them.
    costs.settings(ch_games.storage, ch_games.storage.get_game(ch_games.sdk))
    script = _script()
    from avn_analytics.ch.pages import compare_wave_c

    names = [page.name for page in script.PAGES]
    assert len(names) == len(set(names))
    assert {"games", "live", "overview", "sessions", "performance", "churn"} <= set(names)
    assert {entry["name"] for entry in compare_wave_c.ENTRIES} <= set(names)
    games = ["--game", ch_games.sdk, "--game", ch_games.parity]
    with pytest.raises(SystemExit) as stopped:
        script.main([*games, "--days", "7", "--from", "2026-09-01", "--to", "2026-09-29"])
    output = capsys.readouterr().out
    assert stopped.value.code == 0, output
    assert "DIFFERENT" not in output and "failed" not in output
    # every page, once per game (Games list once), the ranged ones once per range
    assert output.count("Games list totals") == 1
    assert output.count("Churn risk") == 2 and output.count("Overview") == 4
    assert output.count(" same") >= 10


def test_compare_script_reports_a_difference(ch_games, monkeypatch, capsys):
    script = _script()
    page = script.PAGES[1]
    broken = replace(page, clickhouse=lambda clickhouse, storage, case: {"recent_events": -1})
    case = script.Case(games=(ch_games.sdk,), game=ch_games.sdk, start=None, end=None)
    assert script.compare(broken, ch_games.storage, ch_games.clickhouse, case, False)
    output = capsys.readouterr().out
    assert "DIFFERENT" in output and ".recent_events" in output
    with pytest.raises(SystemExit):
        script.main(["--pages", "nothing"])
