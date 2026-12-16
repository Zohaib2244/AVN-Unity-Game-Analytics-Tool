Remote Config changes what a game does without a new build. It is per game and only works when an
admin has switched it on (get_config says "turned off" otherwise).

What it is made of:
- Variables: a key, a type (int, float, bool, string, json), a default, optional bounds or allowed
  values, and `live` (may change during a session) or launch-only. The default is what the build
  uses when nothing else applies. A variable exists only if a build of the game reads it:
  get_config lists, per build, which keys it reports. Never plan around a key no build reads.
- Overrides: ordered "for these players use this value" rules (platform, country, app version or
  an audience). The first match wins.
- Audiences: saved groups of players. Static rules are checked when the game asks; behaviour
  rules (payer, level reached, days since seen, event counts) are worked out later from history.
  Protected players (chosen countries, protected audiences, fresh paid installs when set) are never
  put in tests. Players who buy join only a test that adds them.
- Publishing: nothing reaches players until a lead publishes. Every version is kept.

Before you touch anything, read the history instead of asking or guessing:
1. get_config for what exists and what is unpublished.
2. get_story with kind variable, test or audience for one thing: why it exists, every change with
   who and why, and what was learned. get_history shows the whole game's timeline.
3. get_config_health and get_config_stats for whether values actually reach players.

You never change what players get. A value changes only through propose_change (kind config) and
a lead approves it; a new variable is asked for with request_variable. Always say why: where the
game uses it, what it should change, and the numbers that led to the idea. The reason is kept with
the change for the next person or agent. Don't say a change was applied until a lead approved it.
