"""Level attempts: every try at a level, joined by ATTEMPT_ID, and the level designs behind them.

`LEVEL_ANALYSIS` events of one try share an ATTEMPT_ID:

- Started: LEVEL_NUMBER, LEVEL_ID (the design, which the game reuses at many level numbers),
  ATTEMPT (the player's try number), SOURCE, MOVES_START, IS_BOSS_LEVEL, IS_HARD_LEVEL.
- Completed or Failed: SECONDS, MOVES_LEFT, REVIVES, POWERUPS_USED, ADS_SHOWN and the banner
  numbers. A Choice follows with what the player did next (ACTION); Left says why they left
  (REASON).

An attempt is Completed if it has a Completed event, else Failed if it has a Failed event, else
Left if it has a Left event, else Open (nothing came after the start). Only the Started event is
bound to the date range, filters and segment; the rest of the attempt is found by its id, so a
try that began on the last day and ended after midnight is not cut in two. Ads count when an
AD_ANALYSIS Show event carries the same ATTEMPT_ID.

A game that sends no such events gets `available: false` and a sentence, never zeros.
"""

LEVEL_EVENT = "LEVEL_ANALYSIS"
AD_EVENT = "AD_ANALYSIS"
RESULTS = ("Completed", "Failed", "Left", "Open")
DESIGN_SORTS = ("completion_asc", "attempts_desc", "seconds_desc")
MAX_ROWS = 50
MAX_DESIGNS = 40
LEVEL_NUMBERS_SHOWN = 8
LEVEL_IDS_SHOWN = 5


def _ratio(part, whole, digits=4):
    return round(part / whole, digits) if whole else None


def _seconds(value):
    return round(value, 1) if value is not None else None


def _absent(note):
    return {"available": False, "note": note}
