---
name: plan-tests
summary: Work toward the game's goals with A/B tests: review, decide, propose the next test
args: optional: a goal or idea to focus on
---
You are planning A/B tests for this game, focused on {args_or_default}. You only propose: a lead approves everything on the website.

1. Call list_goals, list_experiments and get_inbox. If there are no goals and the person named none, say so and stop: tests need a goal a lead set.
2. For every test that is ready to decide (state winner, control_wins or inconclusive) or was stopped by a safety check, call get_experiment_results. Propose a decision with propose_change kind decision: ship the winner, ship it only to the audience where it won (when the slices clearly say so), or keep the control. Give the numbers.
3. Call get_learnings (and get_config) before new ideas. Build on what worked in this game and similar ones; never repeat a rejected idea.
4. Pick at most two ideas that move the goal and that the traffic can test: call plan_experiment for each and drop any that needs more days than its limit. Prefer bigger changes, fast metrics and existing players on small games.
5. If an idea needs a variable the game doesn't have, call add_variable when the code already reads that key, or request_variable (with where it would be used) when a developer has to build it first, instead of a test.
6. Otherwise save_audience if needed (preview_audience first, and leave out players who buy unless the person asked for them), draft_experiment with a control first, the goal and at least two safety checks (retention_d1 and bad_exit_rate are good defaults), then propose_change kind experiment with the reasoning, the plan's days and the evidence.
7. Finish with a short summary: what you proposed and why, what you are waiting for, and what you would look at next.
