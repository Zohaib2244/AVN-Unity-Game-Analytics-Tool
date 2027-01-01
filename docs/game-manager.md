# Using an agent as your game manager

The game's memory lives on this server, not in a chat: the events, the builds and what changed in
them, published config, findings, decisions and the next-build list. Any agent that connects can
read it and carry on where the last one stopped.

## Set up

1. On **Agent access**, create a key for your game. Under **What it may change**, tick what the
   agent may do: save findings and drafts, run the A/B tests, edit Remote Config. A new key has all
   three on; untick any you don't want it to have. Everything is set here, per key.
2. Choose **Connect** and follow the steps for Claude Code or Codex on the computer that has the
   game project.
3. For tests and config: switch Remote Config on for the game (**Experimental** page). The
   game's **Tests → AI** setting is for NutBot and the planner and doesn't affect a key.
4. Add the job description below to the game project's `AGENTS.md` (or `CLAUDE.md`).

## Job description to paste into the game project

```markdown
## Game manager

This game's analytics and history are in the `avn-analytics` MCP server.

- Before advising or changing anything, read `get_history` and `get_next_build`.
- Judge ideas from the analytics tools. Say how many players a number rests on, and don't call a
  winner from a handful.
- Save what was decided or learned with `record_finding`: why, what was done, how it turned out.
- Changes that need a build go in `add_to_next_build`. When one ships, mark it done with the
  version.
- A/B tests: `plan_experiment`, `draft_experiment`, then `get_experiment_room` and
  `start_experiment` (or `queue_experiment` when another test is using the players). If your key
  can't start tests, use `propose_change` so I can. Read `get_experiment_results` and tell me in
  plain words what is ahead and what to do.
- Before touching a variable, test or audience, read `get_story` for it: why it exists, what was
  tried, what was learned. Say why in everything you save, because the next agent starts from it.
- A new variable: `add_variable`, with the key and type the code reads. It waits in the draft until
  it is published (`publish_config` if your key may, otherwise I publish it and a value changes only
  through `propose_change`, kind `config`). Give a `why` with every change, and tell me what you did
  and what you expect.
- Weekly review, when I ask for it: what shipped, how the numbers moved, what we learned, then
  two lists: change now with Remote Config, and change in the next build.
- Commit messages are the change log players' numbers are compared against: say plainly what
  changed.
```

## What a key can do

Every key can read the game's analytics, history, config, tests and next-build list.

| Permission on the key | Tools | What the agent can then do |
|---|---|---|
| **Save findings and drafts** | `record_finding`, `add_to_next_build`, `update_next_build`, `add_variable`, `request_variable`, `save_audience`, `draft_experiment`, `propose_change`, `record_learning` | Write to the timeline and the next-build list, draft tests, audiences and variables, and put proposals in the inbox. Nothing reaches players. |
| **Run the A/B tests** | `update_experiment`, `delete_experiment`, `get_experiment_room`, `start_experiment`, `extend_experiment`, `pause_experiment`, `stop_experiment`, `ship_experiment`, `refresh_experiment`, `queue_experiment`, `unqueue_experiment`, `order_queue`, `set_test_queue`, `update_audience`, `delete_audience`, `save_goal`, `delete_goal`, `decide_proposal`, `withdraw_proposal`, `save_game_profile`, `delete_learning` | Run the whole test pipeline: edit and delete drafts, start, extend, pause, resume and stop tests, queue and reorder them, ship a winner, answer the inbox. |
| **Edit Remote Config** | `update_variable`, `archive_variable`, `save_override`, `delete_override`, `order_overrides`, `publish_config`, `rollback_config`, `update_game_settings`, `decide_variable_request` | Change variables and overrides, publish a version, roll one back, change the protection settings. |

Running tests and editing config include saving. Each tool does exactly what the website's button
does, so a test an agent starts behaves like one a lead started.

Things that stay with a person: what the AI may do on its own (`ai_mode` and planner runs, set by an
admin under **Tests → AI**), which keys exist and what they may do, and a game's features. A key
can only see the games it was made for.

Every change that reaches players needs a reason (`why`), and every change is written to the game's
change log (**Config → Audit**, or `get_config_audit`) as `mcp:<key name>` and shown as the AI, next
to the people's changes. To stop an agent, untick its permission or switch the key off: it takes
effect on the next call.

A key that works as a link (for ChatGPT) keeps its permissions: whoever has the link can do what the key may, so keep it private.

Release notes don't need the agent: the Unity editor plugin sends the version, commit subjects and
notes after a build (**AVN → Release Notes**).
