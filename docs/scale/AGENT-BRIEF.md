# Brief for agents working on the scale plan

You are one worker in a multi-agent run managed by an Opus "manager". Read, in order:
`AGENTS.md` (repo rules, they apply in full), `docs/scale/PLAN.md` (why, design rules in
section 3, your workstream in section 4), and the inventory files next to it for the routes and
tools you touch.

## Setup
- You are in your own git worktree, made from `scale/main`. First: `git switch -c <your branch>`
  (the name is in your task), then `scripts/setup.sh` (creates `.venv`, `npm ci` in `web/`).
- Run tests through `scripts/check.sh`, or `. scripts/_env.sh` first for single test files
  (SQLite 3.51.3+ comes from there). While working, run only the test files you touch; run the
  full check once at the end, ONLY as `flock /tmp/claude-1000/avn-check.lock scripts/check.sh`
  (the same for a full pytest run). Several agents share this machine's 16 GB of RAM; unlocked
  parallel checks were killed for memory. Don't start servers you don't stop.

## Rules
- Never read or modify a real data directory; synthetic data only (`tests/synthetic*.py`,
  `scripts/benchmark.py --dir <scratch dir>`). Never touch /mnt or /opt.
- Keep the repo generic: no hostnames, IPs, domains, game names or personal details.
- Never push, merge, tag, deploy, or open a PR. Commit on your branch only, in logical commits.
  End each commit message with:
  `Co-Authored-By: <your model name> <noreply@anthropic.com>` (Claude) or nothing extra (Codex).
- Summaries follow the design rules in PLAN.md section 3, especially: exact or not used (a parity
  test against today's live path), store what was sent and interpret at read time, keyed by
  facts `id`, bounded transactions, own `VERSION`, never bump the facts `SCHEMA_VERSION`.
- New env vars go in `config.py`, `.env.example`, README's configuration table and
  `compose.yaml` where the service needs them.
- UI work follows `.claude/skills/ux-audit/rules.md` and the `ui-review` skill (three widths,
  dark and light); say which screens and states you looked at.
- Don't change files outside your workstream's scope unless you must; if you must, say why in
  the commit message and in your report. Another agent may be editing the neighbouring module.
- If you are blocked on a decision only the owner can make, stop and say so; don't guess.

## Can be stopped at any time
The owner may stop the run to save allowance. Commit work in progress on your branch at every
milestone (a `wip:` commit is fine), so a stop loses at most a few minutes of work. After a
stop, a new agent continues from your branch and the run log.

## Finish
1. `scripts/check.sh` green.
2. Measure before/after on the synthetic benchmark when your work is about speed.
3. Update docs (`AGENTS.md` layout notes, `docs/`).
4. Report: what you built, files, tests added, measurements, anything left undone or doubtful,
   and the last line exactly: `BRANCH <name> HEAD <sha> CHECK <passed|failed>`.
