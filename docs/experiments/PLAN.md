# Remote Config, Audiences, A/B tests and an AI test planner

Status: **approved, phases 1–4 built on branch `feat/experiments`** (2026-12-03); phase 5 has
its first step (winners per audience, self-adjusting tests). The SDK contract is in
[SDK.md](SDK.md). Owner answer still open: section 17 (the planner defaults to triggers only,
3 runs per game per day, only for games an admin has turned Remote Config on for).

The aim is to change how a game behaves without shipping a build, give different player groups
different values, measure which values win, and let an AI agent suggest and design that work
toward a goal the lead sets. The owner's answers that shaped this plan are in section 1. The
question still open is in section 17.

---

## 1. Decisions already taken

| Topic | Decision |
|---|---|
| Firebase | AVN serves Remote Config itself. Firebase Remote Config stays alongside until each game has moved. Crash reporting stays with Crashlytics for now. |
| Crashes, ANRs, device performance | **Not in this plan.** The existing bad-exit rate (`stability.py`) is used only as a safety check on tests. |
| Platforms | Android and iOS. |
| Unity SDK | The owner changes the C# code. This plan lists exactly what to add (section 15). |
| Variable types | Simple values only: integer, decimal, true/false, text, small JSON. No content bundles. |
| Goals and metrics | All the usual ones (section 7.3). **The lead picks** the goal metric and safety checks for each test. |
| Highest AI level | **Proposals only.** The AI never starts, stops or ships a test by itself. A lead approves every change players would see. |
| Protected players | Built in: payers, paid-campaign installs in their first N days, chosen countries. More kinds later. |
| When changes apply | Both: at launch, and live during a session for values marked "live". |
| Roles | The existing roles (admin, lead, member). No new ones. |
| Approvals | On the website only. |

---

## 2. What already exists to build on

- **Recording config values.** Games already send `REMOTE_CONFIG_ANALYSIS` with `RC_` keys, and
  `player_summary._settings` shows the latest values per player. The new SDK keeps this event and
  adds fields to it.
- **Audience conditions.** `segments.py` (events, aggregates, install-source words, explicit player
  lists), `player_chips.py`, the group library (`group_library.py`) and the lifetime rows per
  player (`player_lifetime.py`: first seen, revenue, purchases, levels, ad shows, attribution).
  An audience is a saved segment.
- **Metric readers.** Retention, LTV and acquisition (`player_reads.py`), ads (`ads.py`), levels
  (`level_rows.py`), sessions (`session_report.py`), bad exits (`stability.py`). All of them
  already take a segment, so "the players in variant B" is one more segment condition
  (`{"players": [...]}` or a new `experiment` condition).
- **Proposal cards.** `nutbot_proposals.py` already has NutBot build something, validate it with
  the same models the page uses, and show it as a card a person applies. The approval inbox
  extends this.
- **Background worker.** `materialize.py` runs short turns per game. Audience membership,
  experiment results and the agent's triggers become more of those turns.
- **Agent runtime.** `nutbot_acp.py` (Claude, Codex, OpenCode), the usage ledger and allowance
  windows (`nutbot_limits.py`).
- **Roles.** `auth.py`: admin, lead, member per workspace.

---

## 3. Traffic: what tests are realistic

Over the last two weeks most games had **10 to 350 new installs a day**, plus a few bigger ones.
A test can only find a difference larger than the noise, and the time it needs is set by
installs, not by clever statistics.

Installs needed to detect each difference (two variants, about 80% chance of detecting it):

| Goal metric | Difference to detect | Installs needed (both variants) |
|---|---|---|
| D1 retention (around 35%) | +5 points | ~2,900 |
| D1 retention | +3 points | ~8,000 |
| D7 retention (around 10%) | +2 points | ~7,700 |
| D7 revenue per install (outliers capped) | +20% | ~4,900 |
| D7 revenue per install | +10% | ~19,600 |
| Ads shown per active player-day | +10% | ~3,100 player-days (existing players count, so fast) |

Days to finish when all new installs enter the test (plus the 1 or 7 days of waiting for the
metric itself):

| New installs per day | D1 retention +5 pts | D7 revenue +20% |
|---|---|---|
| 30 | ~100 days (not practical) | ~165 days (not practical) |
| 150 | ~20 days | ~33 days |
| 350 | ~9 days | ~14 days |
| 1,000 | ~3 days | ~5 days |

What this means for the design:

1. **A planner comes first.** Before any test starts, the page and the AI show "at your current
   installs this needs about N days and can only detect a change of X". Tests that can't finish
   are flagged as such (section 7.4).
2. **Small games test big changes, use fast metrics and test existing players.** Ad frequency,
   difficulty and rewards change daily metrics (ads per day, levels per day, session length)
   that existing players show within days.
3. **Two variants by default.** Three or more only on big games.
4. **Pooling across similar games** (section 10.3): the same change tested on three similar
   small games together counts as one bigger test.

---

## 4. Concepts

| Concept | What it is |
|---|---|
| **Variable** | A key the game reads: name, type, default, bounds (min/max or allowed values), "live" or "at launch", description, which builds know it. |
| **Variable request** | A variable someone (person or AI) wants but no build has yet: name, type, default, bounds, where in the game it is used, why. |
| **Override** | "For audience X (or build/country/platform), use value V." Ordered; the first that matches wins. |
| **Config version** | A frozen, validated snapshot of every variable, override and running test. Publishing makes a new version. Any older version can be restored. |
| **Audience** | A named group of players defined by conditions. *Static* audiences use what the device sends with each request (country, platform, version, build, device tier, days since install). *Behavioural* audiences use history (payer, level reached, revenue, install source, churn risk) and are worked out by the worker. |
| **Experiment** | Variants (each a set of variable values), a target audience, the share of it to enrol, a goal metric, safety checks, a planned length, and a layer. |
| **Layer** | A set of variables. Two running experiments in the same layer never share a player; experiments in different layers may. This keeps an ad test and a difficulty test from muddling each other. |
| **Holdout** | A fixed share of players (default 5%, per game) who are never enrolled in any test, to measure the long-term effect of everything shipped. |
| **Protected audience** | Players no test may enrol (payers, fresh paid installs, chosen countries). |
| **Goal** | A target the lead sets: metric, target value, audience, deadline ("D7 revenue per install ≥ $0.12 for new US installs by 2027-02-01"). The AI works toward goals. |
| **Proposal** | Anything the AI (or a member) wants changed: a variable request, an audience, an experiment, a decision. It waits in the inbox until a lead approves it. |
| **Learning** | A recorded result with its evidence ("interstitial every 60s instead of 90s: +11% ad revenue, −2 pts D1, casual puzzle games, 2 tests") used to plan the next test. |

---

## 5. Delivering config to the game

### 5.1 Endpoint

`POST /v1/config` on the **ingest app** (public, same game API key as `/v1/events`).

Request (small JSON, gzip allowed):

```json
{
  "player_id": "…", "session_id": "…",
  "app_version": "1.4.0", "build": "41", "platform": "android",
  "device": {"tier": "low", "ram_mb": 3072, "os": "13", "model": "…"},
  "installed_at": "2026-11-30T10:00:00Z",
  "manifest": {"hash": "ab12…", "keys": [{"key": "ad_interval", "type": "int", "default": 90, "live": true}]},
  "have": {"config_version": 17, "etag": "…"}
}
```

`manifest` is the list of variables compiled into this build, so the server learns which builds
know which keys. It is sent in full only when its hash is new to the server, and otherwise as just
the hash.

Response:

```json
{
  "config_version": 18, "etag": "…",
  "values": {"ad_interval": 60, "starter_pack_price": "2.99"},
  "live": ["ad_interval"],
  "experiments": [{"id": "e12", "variant": "B"}],
  "refresh_seconds": 900
}
```

Returns `304` when `have.etag` still matches. Only keys whose value differs from the build's
default are sent.

### 5.2 How the server answers quickly

- On publish, each game's config version is compiled once into a ready-to-evaluate structure kept
  in memory by the ingest process. A version counter in the registry tells it to reload.
- **Static** audience rules are checked from the request.
- **Behavioural** membership is one indexed lookup: `audience_members(player, audience_id)` in the
  game's database, kept current by the worker.
- **Assignment** is deterministic and needs no write on the request path:
  `bucket = sha256(experiment_salt + player_id) mod 10000`. The holdout uses its own salt per game.
  The same player always lands in the same variant.
- **First enrolment** is written later from the `Applied` event (5.3), not by the endpoint. The
  endpoint never writes, so a slow disk cannot slow it down.
- At the current traffic this is a few thousand requests per hour per game, which is fine for
  SQLite.

### 5.3 What the game reports back

`REMOTE_CONFIG_ANALYSIS` keeps its existing `RC_` keys and gains:

| STATE | Sent when | Parameters |
|---|---|---|
| `Applied` | Once per launch, and after a live update | `CONFIG_VERSION`, `SOURCE` (`fresh` / `cached` / `default`), `EXPERIMENTS` (`e12:B,e15:A`), `FETCH_MS` |
| `Exposed` | First time in a session the game *reads* a key that a running test changes | `KEY`, `EXPERIMENT`, `VARIANT` |
| `Failed` | Fetch or parse failed | `REASON` (`timeout`, `http_5xx`, `offline`, `bad_json`, `type_mismatch`), `KEY` when a single value was rejected |

The difference between `Applied` and `Exposed` matters. A shop-price test should count only the
players who opened the shop, not every player who launched the game ("triggered analysis").
Results show both.

---

## 6. Audiences

- **Defined** with the existing condition editor (`RuleFields`/`ConditionEditor`), plus
  "static" fields: country, platform, version and build range, device tier and RAM band, days
  since install, install source.
- **Size preview** before saving: players in the last 7 and 28 days, new installs per day, payers
  among them. The AI tool returns the same.
- **Membership:** behavioural audiences are recomputed by the worker each turn from the kept
  lifetime rows (`player_lifetime`), with the live tail added. Only players seen in the last N
  days (default 30) are stored.
- **Sticky enrolment:** a player keeps their variant for the whole test even if they later leave
  the audience (for example, they become a payer). Otherwise the test would measure a different
  mix of players over time. Protected audiences are the exception, as an option per test:
  "remove players who become payers" stops sending them the variant from then on, and the
  results say how many were removed.
- **Uses:** overrides ("low-end devices get fewer particles"), experiment targeting, protected
  lists, goals, and the Players page filter (an audience is a saved player group, kind
  `audience`).

---

## 7. Experiments

### 7.1 Lifecycle

`Draft → Scheduled → Running → (Paused) → Analysing → Decided (Shipped / Shipped to audience /
Rolled back / Inconclusive) → Archived`

- **Start** (lead): checks that the audience exists and is big enough, there is no clash in the
  layer, every variable is in a build that is live with at least X% of the audience, the values
  are within bounds, and the protected audiences are excluded. Shows the planner's estimate.
- **Gradual start:** 10% of the planned share for the first 24 hours, then the full share
  automatically if no safety check trips. This catches broken values before they reach many
  players.
- **Stop or roll back:** at any time. Enrolled players go back to the control value on their
  next fetch.
- **Ship:** write the winning values as the new defaults, or as an override for one audience
  only.

### 7.2 Results page (plain words first)

> "**B wins** on D7 revenue per install: about **+$0.021 (+14%)**, 94% likely better than A.
> Day-1 retention unchanged. Bad exits unchanged. 3,412 players, 18 days."

Below that, per metric: value per variant, difference with a range, chance of being better,
players, and enough-data status. Below that: a breakdown by audience slices (country tier,
device tier, payer, install source) so winners that hold only in one slice show up. That
breakdown feeds personalisation (section 9).

### 7.3 Metrics catalogue (the lead picks)

The lead picks one **goal metric** and two or more **safety checks** for each test.

- **Retention:** D1, D3, D7, D14.
- **Revenue per install** (ads + purchases, USD) by D1, D3, D7, D14. Purchase conversion.
- **Per day:** revenue per active player, ads shown, interstitials per session, rewarded opt-in
  rate, session length, sessions.
- **Progress:** highest level by D1/D3/D7, level completion rate, tutorial completion, drop-off
  at level N.
- **Health (safety checks only):** bad-exit rate (`stability`), ad failure rate, config fetch
  failures.

Each metric is computed by the existing readers with the variant's players as a segment, so the
numbers match the rest of the app.

### 7.4 Statistics

- **Bayesian** comparison with "chance of being better" and "expected loss if we pick it". Safe
  to look at every day; this is what Firebase A/B testing and most game tools use.
- **Revenue outliers** capped at the 99th percentile of the test (stated on the page), so one
  whale doesn't decide a test.
- **Pre-period adjustment** (CUPED) for tests on existing players: uses each player's previous
  14 days to remove noise, often halving the time needed.
- **Decision rule** (shown, editable per test): stop when expected loss < threshold **and** the
  minimum length is reached (at least 7 days, so weekdays and weekends are covered).
- **Sample ratio check:** if a 50/50 test gets 46/54, the assignment is broken (a build without
  the key, a crash in one variant). Results are blocked and the lead is told why.
- **Planner:** from the game's current install rate, active players and the metric's variance,
  it estimates days to finish and the smallest difference it can detect.

### 7.5 Safety checks run by the system, not the AI

Every worker turn compares each running test's safety metrics with control. On a clear breach
(for example bad exits +50% with enough players) the system **rolls the variant back to control
automatically**, marks the test "Stopped by safety check" and tells the lead in the app. This is
the one automatic action, and it only ever returns players to the known state.

---

## 8. Roles and approvals (existing roles)

| Action | Member | Lead | Admin |
|---|---|---|---|
| View config, audiences, tests, results | yes | yes | yes |
| Draft audiences, variable requests, tests; comment | yes | yes | yes |
| Publish config, start/stop/ship tests, approve proposals | — | yes | yes |
| Set goals, protected audiences, holdout share | — | yes | yes |
| AI settings per game (off / advise / propose), agent allowance | — | — | yes |

Approvals happen on the website: an **inbox** per workspace with every pending proposal, who or
what made it, why, the planner's estimate and a diff of what players would get.

---

## 9. Personalisation ("each player gets what works for players like them")

Three steps, each useful on its own:

1. **Winners per audience (first).** The results breakdown already shows "B wins on low-end
   Android, A wins on high-end". One click ships B as an override for that audience only. Plain
   A/B tests, with a decision per slice. Slices must be chosen *before* the test, or be confirmed
   by a follow-up test, because a test cut 20 ways will "find" winners by chance.
2. **Self-adjusting tests (bandits).** A test type in which traffic shifts toward whichever
   variant is doing better **inside each slice** (Thompson sampling), while 10–20% keeps
   exploring. Players are assigned at enrolment only, so nobody flips mid-play. It suits
   decisions that pay off quickly (ad frequency, reward size) and needs a fast metric (same-day
   revenue, D1). The lead approves the bandit once, with its bounds; the shifting is
   arithmetic, not an AI decision.
3. **Per-player choice (later, big games only).** A model predicts, from a player's features
   (country, device, level, session pattern, payer odds), which variant gives the best goal
   value, and the endpoint serves that. It is always compared against the holdout and the plain
   winner, so you can see whether it really earns more. It needs tens of thousands of enrolled
   players per decision, so it fits the largest games only.

---

## 10. The AI planner

### 10.1 Settings per game (admin)

- **Off:** no AI access to these features.
- **Advise:** answers questions and drafts things only when asked in NutBot.
- **Propose:** also wakes up by itself (10.4) and fills the inbox with proposals.

There is no higher level. Approval by a lead is always required.

### 10.2 The goal loop

```
Goal (set by a lead)
  → read the game: funnel, where players drop, ad/IAP mix, past tests, learnings
  → ideas backlog: hypothesis, expected effect, the evidence behind it, cost, risk, days needed
  → pick the best idea that the traffic can actually test (the planner)
  → missing variable? → variable request (the developer adds it in a build)
  → build the audience (excluding protected players), the variants, metric and checks
  → PROPOSAL → lead approves / edits / rejects (a rejection with a reason becomes a learning too)
  → running: daily results by the worker (no AI cost)
  → decision point reached → AI reads the result, proposes ship / ship to audience / stop /
    follow-up test
  → writes a learning → updates the backlog → next idea
```

The AI may save **drafts and audiences** freely. They change nothing for players until used. It
can never publish, start, stop or ship.

### 10.3 Learnings across similar games

- Each game gets a **profile** (lead-edited, AI-suggested): genre, core loop, session style, how
  it earns (ads / purchases / both), main countries, typical device tier.
- Each learning keeps its game, its audience, its numbers and how strong the evidence was.
- When planning for game X, the AI reads learnings from games with similar profiles and **treats
  them as a starting guess, not a result**. A test on X is still required, but the guess makes it
  shorter, as a prior in the statistics, and ranks ideas better.
- Games marked "different" (another genre or business model) don't share learnings unless the
  lead links them.
- **Pooled tests:** the same variable and change on several similar small games can be proposed
  as one test, with results shown per game and combined.

### 10.3b How the AI remembers: rows, not documents (decided 2026-12-03)

No retrieval-augmented generation and no pile of markdown files. Learnings are database rows
(`experiment_learnings` in the registry): game, the game's profile when it was written,
variable, change, audience, effects per metric, evidence strength, status, a one-line summary
and notes. Tools filter them exactly (same variable, similar games, enough evidence) and every
estimate cites the rows it used. Free-text search is a plain LIKE over the summary and notes:
there are a few hundred rows at most, and the pinned SQLite has no FTS5. General know-how lives in
a short skill file (`nutbot_skills/plan-tests.md`). Vector search would only be worth adding later,
as one extra tool, for large amounts of unstructured text.

### 10.4 When the agent wakes up (costs allowance)

The worker does all the counting with no AI. The agent runs only on these triggers:

- a test reached its decision point, or a safety check tripped;
- a variable request is now live in a build;
- a goal's weekly review;
- a lead asks in NutBot.

There is a per-game cap on agent runs per day, and runs follow the existing allowance order. If
the allowance is used up, nothing changes for players: running tests continue under the
system's rules.

### 10.5 What-if estimates, always with the "why"

"If ad interval goes 90 → 60s for new US installs: D7 revenue per install likely +6% to +15%,
D1 retention likely −1 to −3 points."

Every estimate has an **Explain** section that opens to show:

- the evidence: which past tests and learnings, from which games, how similar those games are,
  and their numbers;
- natural evidence: players who already had different values through older configs, with the
  caveat that they were not randomised;
- the arithmetic: baseline × effect, the range, and what widens it;
- assumptions and what would prove it wrong;
- confidence (low / medium / high) and "the cheapest test that would settle it".

Estimates are labelled as estimates everywhere and never shown as results.

---

## 11. Error handling and management

**In the game (SDK)**

- Launch fetch has a timeout (default 2 s) and never blocks startup. It falls back to the
  cached config from the last success, then to the build's defaults.
- The cache is written atomically with its version, so a half-written file is ignored.
- A value of the wrong type or out of the build's bounds is rejected for that key only (keeps
  the default, reports `Failed`, `type_mismatch`).
- Keys the build doesn't know are ignored. Keys the server didn't send keep their defaults.
- Live refresh happens on foreground and every `refresh_seconds`, with back-off on errors. Only
  keys marked live change mid-session, and the game gets an `OnUpdated` callback.
- Offline: cached values are used and `Applied` is reported with `SOURCE cached` when events next
  upload.

**On the server**

- Every save is validated (type, bounds, size). Publish compiles and checks the whole version
  before switching, and the switch is atomic. Every version can be restored with one click.
- **Kill switches:** per variable (back to default), per test (back to control), per game (send
  nothing, games use defaults).
- **Config health panel** per game: % of launches on fresh / cached / default config, fetch
  failures by reason and build, builds missing a running test's keys, `Applied` vs. `Exposed`,
  sample ratio checks.
- The endpoint is rate-limited per player and game. Bad requests get clear 4xx answers and never
  stop the game working.
- **Audit log:** every change with who (person or AI, plus the approving lead), when, before →
  after, and the reason. Shown per game. Usage counting goes through `usage.py`.

**Experiments**

- Start is refused on: layer clash, audience too small for the plan, variable not in a live
  build, value out of bounds, protected audience overlap.
- Alerts in the app: sample ratio mismatch, safety rollback, test past its planned length, audience
  size changed by more than half, enrolment far below plan.

**AI**

- Every proposal is validated by the same models the pages use (like `nutbot_proposals.py`). The
  AI can't approve its own work, can't go outside bounds, and has a cap on open proposals per
  game.
- Every AI action is stored with its reasoning and evidence. A rejected proposal and its reason
  are kept, so the AI doesn't propose it again.

---

## 12. NutBot and MCP tools

**Read** (NutBot, and the outside MCP server via `READ_ONLY_TOOLS`):

`get_config` (variables, overrides, version, history), `get_config_health`, `list_audiences`,
`preview_audience` (size, makeup, installs per day), `list_experiments`, `get_experiment_results`
(plain summary + per-metric + slices), `plan_experiment` (days needed / detectable difference),
`list_goals`, `get_learnings` (with similarity filter), `estimate_change` (what-if with its
explanation), `get_audit_log`, `get_inbox`.

**Write** (NutBot only, game set to Advise or Propose; never on the outside MCP server):

`request_variable`, `save_audience`, `draft_experiment`, `propose` (wraps a draft as an inbox
item with its reasoning), `propose_decision` (ship / ship to audience / stop / follow-up),
`record_learning`, `update_game_profile` (proposal).

**Slash skills:** `/goal` (work toward a goal), `/test-idea` (turn an idea into a planned test),
`/review-tests` (what to decide this week).

The outside MCP server stays read-only. Whether outside agents may also draft proposals is a later
decision.

---

## 13. Website pages

1. **Config:** variables (value, default, bounds, live, builds that know it), overrides, publish
   with a diff, version history, health. Variable requests as a tab.
2. **Audiences:** list with size and trend, editor (existing condition editor), protected
   audiences, holdout.
3. **Tests:** running / to decide / past. The guided "new test" steps (which variables, which
   audience, variants, goal and checks, plan), with a short summary of the choices. The results
   page as in 7.2.
4. **Goals and AI:** goals with progress, the inbox, learnings, game profile, AI setting.

These follow `ux-audit/rules.md` and the owner's preferences: guided steps for complex setup,
answers before detail, no stacked control rows.

---

## 14. Build order

| Phase | Delivers | Size |
|---|---|---|
| **1. Config core** | Variables + manifest, overrides by build/country/platform/version, versions and rollback, `POST /v1/config`, `Applied`/`Failed`, config health, audit log, Config page, read tools. Works for humans end to end. | L |
| **2. Audiences** | Static + behavioural audiences, worker membership, size preview, protected audiences, holdout, Audiences page, audience tools. | M |
| **3. Experiments** | Layers, assignment, enrolment from `Applied`/`Exposed`, metrics via existing readers, statistics, sample ratio check, planner, gradual start, safety rollback, ship / ship to audience, Tests pages, experiment tools. | L |
| **4. AI proposals** | Goals, inbox and approvals, write tools, agent triggers and caps, learnings, game profiles, what-if with Explain. | L |
| **5. Personalisation** | Per-audience winners (mostly in phase 3), bandit test type, per-player choice for big games. | M → L |

Each phase ships behind a setting (per game, under Experimental features; `AVN_REMOTE_CONFIG=true` turns it on for every game; documented in `.env.example` and the README), with tests in `tests/` and `scripts/check.sh`
green. Tables live in each game's database (config, audiences, experiments, enrolments) and in
the registry (goals, inbox, learnings, profiles, audit). All are new tables. Raw events and facts
are never changed.

---

## 15. Unity SDK changes (owner implements)

1. **Defaults registry:** `AVNConfig.Register("ad_interval", 90, live: true, min: 30, max: 180)`
   (int, float, bool, string, JSON). Called before init. This builds the manifest.
2. **Fetch at launch:** `AVNConfig.FetchAsync(timeoutMs: 2000)` → `POST /v1/config` with the
   request in 5.1. Never awaited on the startup critical path.
3. **Cache:** store the last good response (values, version, etag) atomically and load it at
   startup before the fetch returns.
4. **Getters:** `AVNConfig.GetInt / GetFloat / GetBool / GetString / GetJson(key)`. The first read
   of a key that is in a running test in a session sends `Exposed`.
5. **Live refresh:** on app foreground and every `refresh_seconds`, with `If-None-Match`/etag and
   back-off. Fire `AVNConfig.OnUpdated(keys)` for changed live keys only.
6. **Events:** `REMOTE_CONFIG_ANALYSIS` `Applied` / `Exposed` / `Failed` as in 5.3. Keep sending
   the `RC_` values as today.
7. **Firebase bridge (during the move):** the game reads through `AVNConfig` only. The SDK can
   fall back to Firebase values for keys AVN doesn't manage yet.
8. **Context:** include `installed_at`, device tier and RAM in the request. The SDK already
   collects them for `DEVICE_ANALYSIS`.

---

## 16. Not in this plan (possible later)

- Crashes, ANRs and device performance (Crashlytics stays).
- **Ad-network audiences:** sending a list of players' advertising IDs (for example your best
  payers) to Meta, Google or TikTok so their install ads find similar people, or skip people who
  already play. This needs advertising IDs and consent (Apple's tracking prompt on iOS).
- Release gate on crash rate (declined).
- Live-ops schedules (timed events and sales per audience) and in-game messages to audiences.
- Letting outside MCP agents draft proposals.

---

## 17. Open question

- **How often may the agent wake up by itself?** The proposal in 10.4 is: only on triggers
  (decision point, safety stop, variable now live, weekly goal review), capped at 3 runs per game
  per day. Is that right, or should it be more or less often?

---

## 18. Switching it on per game, and choosing the AI agent (added after the build)

- **Experimental features page (admin).** Remote Config is switched on per game, not per server.
  A game without it answers `POST /v1/config` with 404, shows no Config/Audiences/Tests pages,
  and is skipped by the worker, the planner and NutBot's experiment tools. Turning it off keeps
  every draft, version and result. `AVN_REMOTE_CONFIG=true` still turns it on for all games.
  The page also shows a one-line rollout glance per game; the full delivery numbers stay on the
  game's Config page. Suggested rollout: one game first, ship the SDK changes, publish a first
  config, check delivery, then the next game. The ingest app notices a switch within 10 seconds.
- **AI agents page (admin).** The planner and NutBot run through the same agent list. Extra
  agents are instances of Claude or Codex with their own config folder (T3 Code's "provider
  instances"); the page chooses which one NutBot chats and the planner use. `AVN_EXPERIMENT_AGENT`
  is gone: the planner runs for games with the feature on and AI set to "propose".
  An agent can also be an **API key** (Anthropic or OpenAI-style): the key is kept in a 0600 file
  and never shown, the host is limited (`AVN_NUTBOT_API_HOSTS`), and the planner works on it the
  same way, since both use the one harness.
