# A/B testing in AVN Analytics

The per-game Remote Config switch enables Audiences, Tests, Goals, the Proposal Inbox and
Learnings. A team lead or admin starts, pauses, ends and decides a test. Team members with game
access can prepare drafts. Only an admin can change the game's AI mode and planner run limit.

## What players get

Audience rules can combine device and request data with behaviour from event history. The config
service checks static rules on each request. A background pass computes behavioural memberships
for players active in the last 30 days. Custom event rules can count an event at least N times
inside a 1–30 day window, optionally matching a parameter with equality, inequality, contains or
numeric comparisons. “Didn't” rules match players with fewer than N qualifying events; old rules
default to one event in 30 days. Audience edits publish a fresh snapshot when the audience
is in use. The pass replaces membership generations when the audience rules change.

A test needs a published config and a build manifest containing its keys. The first variant is the
control. A player is in one test at a time: every test reserves its own range of buckets in one
shared layer, and a player already in a test is never given a second one. When the running tests
leave too little room, starting another offers an equal split. Players already in a test keep their
variant; only new assignment follows the new ranges. Variant assignment is deterministic for a given player and test.
Once an SDK report records the variant, the assignment is sticky. Pausing blocks new enrolment.
Stopping ends assignment, and shipping publishes either the variant's values as new defaults or
overrides for a selected audience. Unfinished edits elsewhere in the draft stay in the draft.

### The queue

A lead puts drafts in a queue, and the background pass starts them in order (`experiment_queue.py`).
Leads add, remove, reorder and pause; members and agents can only read it, and members cannot edit
or delete a queued draft, because it will start by itself.

- `tests_at_once` (1 by default) is how many tests run side by side. Running and paused tests
  both count; finishing ones do not. With more than one, the tests share the players equally.
- A test that can't start yet (its variable isn't published, no build reads it, its audience is
  gone) is passed over and shows why. So is one that changes the same variable as a test still
  waiting for a decision: shipping that one later would move the values this one is compared with.
- A running test that has its answer (a winner, the control, or inconclusive at its limit) ends
  when that lets a queued test start, with the reason `answered`. Players go back to the current
  values and it waits under To decide. With nothing able to start, it runs on as before.
- The queue never ships a value. The kill switch holds it.
- An approved proposal to start a test joins the queue when there is no free place.

The order is one `rc_settings` record. `GET /v1/games/{id}/experiments` returns it as `queue`, and
`GET .../experiments/queue/plan` estimates when each test starts and how long it takes.

### Who stays out

The global holdout and protected players are excluded from new assignments. Protection can
include selected countries, recent paid installs (off by default) and protected audiences. A test can
also remove enrolled players who later become protected.

Players who buy are kept out too (`protect_payers`, on by default), but a test can add them: with
`include_buyers`, or by aiming at an audience whose rules say `payer: true`. Such a test also keeps
a player who buys while in it. The other protections still apply. Every game gets a ready-made
"Players who buy" audience from the background pass; a deleted one does not come back. The worker
keeps buyers in their own member set (`__buyers`), apart from the other protected players
(`__protected`), so one config request can tell them apart.

## Length, extending and finishing

`max_days` is how long a test takes new players, counted from its start (paused time included).
A lead, or a key that may run tests (`extend_experiment`), can raise it on a running test. Nothing
else changes: no new config version, so buckets, groups, the first-day ramp and results stay.

At `max_days` the pass closes a test whose goal has a follow-up window to new players
(`finishing`): players already in it keep their variant, and it ends with its final verdict after
the UTC day on which the last join's window closes (`results_at`). A goal without a window ends at
once. A finishing test holds no share of the players and no place in `tests_at_once`, so a queued
test starts when it would have before. Its players join no other test. Safety checks still apply,
and a stop by a person or a safety check ends it at once. It cannot be paused or extended.

The planner counts the smaller first day (`ramp_percent`) and reports per variant how many players
have a complete goal by the end date and at the final verdict.

## Results and the background pass

The admin process runs the paced experiment pass, so experiment state and published snapshot
versions have a single writer. The pass uses overlapping receipt-time windows for SDK reports
and deduplicated client-time events for outcomes. It counts per player across versions and builds.
UTC day zero is the date the player first reported their assignment. Later client events join
the result on the following pass, subject to their metric's follow-up window.

Results compare variants with the control, cap extreme per-player revenue, flag sample ratio
mismatches and include platform and country slices. Tests can stop automatically on safety
thresholds or at their time limit. Self-adjusting tests reserve some exploration and steer new
assignments toward arms performing well. Changes to what players get create a published config
version, with test activity in the game's timeline and audit log.

## Config delivery counts

The ingest process also buffers bounded per-request and per-variable delivery counters in memory,
then flushes them about every 30 seconds to `config_delivery_stats`. Player IDs are SHA-256 hashed;
the admin combines server replies and value provenance with SDK `Applied` launch and latency
reports and `FetchFailed` reasons. This telemetry is best effort and expires after 90 days.

## Planner and NutBot

With AI set to Propose, the planner uses the existing NutBot harness and can be woken by a
manual request, a weekly goal review, a variable reaching a build, or an experiment alert. The
daily run limit applies per game. NutBot can review evidence, prepare drafts, request variables
and submit proposals. A lead's approval is required to apply any proposal that changes what
players get.

What-if estimates include the learnings used, their similarity and evidence weights, and an
estimate of the traffic needed to test the change. Results can use an earlier learning as a
prior when a test opts in. An estimate is separate from the test's measured result.
