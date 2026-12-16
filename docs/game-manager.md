# Using an agent as your game manager

The game's memory lives on this server, not in a chat: the events, the builds and what changed in
them, published config, findings, decisions and the next-build list. Any agent that connects can
read it and carry on where the last one stopped.

## Set up

1. On **Agent access**, create a key for your game and turn on **Let it save findings, the next
   build list and config drafts**.
2. Choose **Connect** and follow the steps for Claude Code or Codex on the computer that has the
   game project.
3. For tests and config: switch Remote Config on for the game (**Experimental** page), then set
   **Tests → AI** to **Propose**.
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
- A/B tests: `plan_experiment`, `draft_experiment`, then `propose_change` so I can start it. Read
  `get_experiment_results` and tell me in plain words what is ahead and what to do.
- Before touching a variable, test or audience, read `get_story` for it: why it exists, what was
  tried, what was learned. Say why in everything you save, because the next agent starts from it.
- A new variable: `add_variable`, with the key and type the code reads. It waits in the draft until
  I publish. Config values change only through `propose_change` (kind `config`). Tell me what is waiting for
  me in **Tests → AI**.
- Weekly review, when I ask for it: what shipped, how the numbers moved, what we learned, then
  two lists: change now with Remote Config, and change in the next build.
- Commit messages are the change log players' numbers are compared against: say plainly what
  changed.
```

## What an agent with such a key can do

| Can | Cannot |
|---|---|
| Read the game's analytics, history, config and next-build list | Publish or roll back config |
| Save findings and decisions to the timeline | Delete anything |
| Draft A/B tests and audiences, read the test queue | Start, stop, queue or ship a test |
| Add, finish and drop next-build items | Change events, the dictionary or settings |
| Add a new config variable to the draft, or propose a change to one | See games outside its key |

A key that works as a link (for ChatGPT) can only read.

Release notes don't need the agent: the Unity editor plugin sends the version, commit subjects and
notes after a build (**AVN → Release Notes**).
