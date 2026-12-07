"""NutBot and MCP share this explicit dispatch to the ClickHouse read layer.

Only event-reading functions belong here. Records (saved groups, reports, dictionaries,
configuration) already dispatch through Storage.records and retain their ordinary calls.
"""

from importlib import import_module

from .pages import reader

# Same function signatures, with the ClickHouse client first.
READS = {
    "insights.published_builds": "facets.published_builds",
    "insights.catalog": "catalog.catalog",
    "insights.summary": "summary.summary",
    "insights.funnel": "funnel.funnel",
    "insights.retention": "retention.retention",
    "insights.players": "players_list.players",
    "insights.journey": "insights.journey",
    "journeys.journeys": "journeys.journeys_page",
    "journeys.journey_players": "journeys.journey_players",
    "journeys.player_story": "story.player_story",
    "ads.revenue": "ads.revenue",
    "ads.health": "ads.health",
    "ads.serving": "ads.serving",
    "ads.impact": "ads.impact",
    "stability.stability": "stability.stability",
    "systems.economy": "systems.economy",
    "systems.onboarding": "systems.onboarding",
    "systems.store": "systems.store",
    "acquisition.acquisition": "acquisition.acquisition",
    "acquisition.ltv": "acquisition.ltv",
    "segment_performance.report": "performance.report",
    "session_report.report": "sessions.report",
    "events.activity": "events_page.activity",
    "level_difficulty.find": "levels_difficulty.find",
    "separators.analyse": "separators.analyse",
    "churn_risk.at_risk": "churn.at_risk",
    "counting.count_events": "counting.count_events",
    "compare.versions": "compare.versions",
    "game_setup.setup": "game_setup.setup",
    "game_setup.data_health": "game_setup.data_health",
    "player_groups.compare": "player_groups.compare",
}
# These reads are owned by the parallel remaining-pages branch. Keep their call sites and
# dispatch as soon as the corresponding page function is integrated.
PAGE_DEPENDENCIES = {
    "player_tools.profile": "player.profile",
    "player_tools.raw_events": "player.raw_events",
    "journeys.level_progress": "levels.level_progress",
    "journeys.level_players": "levels.level_players",
    "journeys.level_features": "levels.level_features",
}


class ToolReads:
    clickhouse = None

    def _ch_reader(self):
        if self.clickhouse is None:
            return None
        return reader(self.settings, self.clickhouse)

    def _read(self, function, *args, **kwargs):
        clickhouse = self._ch_reader()
        if clickhouse is None:
            return function(*args, **kwargs)
        key = f"{function.__module__.rsplit('.', 1)[-1]}.{function.__name__}"
        if key in ("level_attempts.attempts", "level_attempts.designs"):
            from . import levels

            storage, game_id, *rest = args
            storage.get_game(game_id)
            return getattr(levels, function.__name__)(clickhouse, game_id, *rest, **kwargs)
        target = READS.get(key) or PAGE_DEPENDENCIES.get(key)
        if target is None:
            raise RuntimeError(f"Unregistered ClickHouse tool read: {key}")
        module, name = target.rsplit(".", 1)
        try:
            implementation = getattr(import_module(f"avn_analytics.ch.pages.{module}"), name)
        except (ImportError, AttributeError):
            if key not in PAGE_DEPENDENCIES:
                raise
            return function(*args, **kwargs)
        return implementation(clickhouse, *args, **kwargs)
