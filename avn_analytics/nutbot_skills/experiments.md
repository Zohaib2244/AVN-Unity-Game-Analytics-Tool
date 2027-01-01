A/B tests compare variants of Remote Config values on real players. Read remote-config first.

Everything you need is already saved here, so don't guess or ask the person who made a test:
- list_experiments: every test, its state and the one-line result. get_experiment_results: one
  test in full. get_story (kind experiment): its idea, setup, every change, proposals, learnings.
- list_goals: what the leads want (the metric and target). Tests need a goal a lead set.
- get_learnings: what earlier tests and the team learned, here and in similar games, including
  rejected ideas and why. get_inbox with include_decided: what was already proposed and answered.
  Never repeat a rejected idea.

Planning a test:
1. plan_experiment first. Traffic is small (most games have 10 to 350 installs a day): drop any
   idea that needs more days than its longest length. Prefer bigger changes, fast metrics (day 1
   retention, first-day revenue), and existing players on small games (enrol all).
2. The idea (hypothesis) is required: what changes, why you expect it to move the goal, the
   evidence with numbers and player counts, and what result would make you ship it. A later reader
   starts from this text.
3. The first variant is the control (the current values). Add at least two safety checks
   (retention_d1 and bad_exit_rate are good defaults). The goal can't also be a safety check.
4. Preview the audience (preview_audience) before saving it, and give it a description. Players
   who buy stay out of every test unless it adds them: set include_buyers, or aim it at the
   "Players who buy" audience with enrol all. Do that only when the person asks, and say so in the
   proposal.
5. draft_experiment, then propose_change kind experiment so a lead can start it. While other tests
   run, an approved test joins the queue (list_experiments, `queue`) and starts by itself in turn. A
   queued test on hold says why in `reason`; tell the lead what would free it.

Reading results: each variant is compared with the control as a difference, a 95% range, the
chance of being better and the expected loss. Check the sample ratio first: if players don't split
as planned the state is "broken" and nothing else can be trusted. States: collecting (too early),
winner, control_wins, inconclusive, broken. Say how many players a number rests on; don't call a
winner from a handful, and don't call one before the shortest length.

Length: when a test reaches max_days it takes no new players. If its goal has a window (day 1
retention: one day), it is then `finishing`: its players keep their variant until the last ones'
window is over, and only then comes the final verdict. A running test that needs longer is given a
higher max_days with extend_experiment; never pause, restart or remake it for that.

Ending: a lead stops or decides a test. Shipping goes through propose_change kind decision (ship
the winner, ship it to the audience where it won, or keep the control). A test that ends without a
decision, or is stopped by a safety check, still leaves a learning with its idea and why it
ended. Record anything else worth knowing with record_learning (an observation, or why an idea
should not be tried), with weak, medium or strong evidence and the numbers behind it.

If your key may run tests (start_experiment, pause_experiment, stop_experiment, ship_experiment,
extend_experiment, queue_experiment, update_experiment and the other tools beside them exist for you), you run the
whole pipeline yourself instead of proposing, and what you do reaches real players:
- Plan, draft, then get_experiment_room before start_experiment. A player is in one test at a time:
  if there is no room, either queue_experiment (it starts by itself in order; get_queue_plan says
  when) or start with the split get_experiment_room offers, knowing every test then needs more
  days. Don't raise tests_at_once (set_test_queue) just to fit another test in.
- Start only tests whose idea, goal, audience and safety checks you would defend. Read
  get_experiment_results before you stop or ship. Don't call a winner from a handful of players or
  before the shortest length; don't stop a test early only because the early numbers look bad, the
  safety checks already stop one that really hurts players.
- ship_experiment ends the test and publishes a new config version. Say in `why` what the numbers
  showed; a winner for one audience is shipped with audience_id. stop_experiment ends it without
  shipping anything and leaves a learning with your reason.
- Every action needs a `why`; it is kept in the audit log under your key's name. When the person
  asked for something specific, do that and say what you did; when you act on your own idea, say so.
- decide_proposal answers the inbox. Don't approve a proposal you made yourself without saying so in
  `note`.
