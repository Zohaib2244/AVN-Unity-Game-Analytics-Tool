# Why AVN Analytics is moving to ClickHouse (plain-language version)

The technical plan is in `PLAN.md` next to this file. This page explains the same thing without
the jargon.

## The short version

The analytics website is slow because of **how the game data is stored**, not because the server
is too weak. We are moving the data into a database called **ClickHouse**, which is built for
exactly this kind of work. Pages that take one to five minutes today should take a second or two.
The move takes roughly six to eight weeks of work, the games and the website look the same to
everyone, and afterwards we stop needing the constant small speed fixes.

## The problem we keep hitting

Our games send small messages to the server whenever something happens: "level 12 started",
"player watched an ad", "player bought coins". Each message is an **event**. We have about
22 million of them, and the number grows every day.

The website answers questions about those events: how many people played today, where players
quit, how much ad money came in. Today:

- the Games list takes **1½ to 3 minutes** to show its totals;
- on our biggest game, the Overview, Sessions, Performance and Churn risk pages **give up after
  5 minutes** without an answer;
- Levels, Content, Players and Ad revenue take **1 to 2½ minutes** the first time.

We checked the server: its processor sits **about 70 % idle** and it has **5 GB of memory free**.
The thing that is maxed out is the **disk**, the part that stores the data. It is busy half of
the time, and for about one sixth of the time everything on the machine is waiting on it.

## Why it is slow: the filing cabinet

Today every event is stored like an **index card in a filing cabinet**. Each card holds
everything about one event: who, when, which game version, which level, and so on.

To answer "how many players did we have today?" the computer has to pull out **every card from
today, one at a time**, read the one line it needs, and put it back. For our biggest game that is
hundreds of thousands of cards. The disk in this server is slow at fetching many small things
from different places, so this takes minutes.

So far, every time a page got too slow we built it a **shortcut**: a small pre-made summary just
for that page. That helps that one page, but:

- each new page, filter or question needs its own new shortcut;
- each shortcut has to be kept up to date and can fall behind;
- when a question doesn't fit any shortcut exactly, the computer goes back to pulling out every
  card, and the page takes minutes again.

That is why the slowness keeps coming back, and why we keep doing small fixes.

## What ClickHouse is

ClickHouse is a free, open-source database made for analytics: counting, adding up and comparing
large numbers of events. It is used by many well-known analytics products for exactly what we do.

Instead of one card per event, it stores the data **by column**, like a spreadsheet where each
column is kept separately and tightly packed:

- all the "which player" values together;
- all the "what time" values together;
- all the "which level" values together.

To answer "how many players today?" it reads only the **time** column and the **player** column,
in one smooth sweep, and skips everything else. Because similar values sit side by side, it can
also squeeze them very small, so there is far less to read from the slow disk in the first place.
And it uses all of the processor's cores at once, which today are mostly sitting idle.

## How it helps us

- **Fast pages:** questions that take minutes today should take about a second, including the
  first time you open a page.
- **No more shortcuts:** pages ask ClickHouse directly. A new page or a new filter is fast from
  day one, without building anything special for it.
- **Less to maintain:** a large part of today's code exists only to build and look after the
  shortcuts. That code is deleted.
- **Less disk space:** the packed columns should take a fraction of today's 49 GB (we will
  measure it), so we can keep every event instead of throwing old ones away after 45 days.
- **Room to grow:** the same setup copes with many more games and players.

## Why ClickHouse and not something else

We looked at the options that would fit one small server:

- **ClickHouse** takes in new events as they arrive, lets many people and NutBot ask questions
  at the same time, and has built-in tools for game questions (funnels, retention, step-by-step
  paths). It is the industry-standard choice for this work.
- **DuckDB** is a lighter option that lives inside the app. It would also be fast, but it is
  less suited to many people using it at once and to data arriving all the time.
- Bigger systems (StarRocks, Druid, Pinot and similar) are built for groups of large servers and
  would not fit on our machine.

ClickHouse was chosen.

## How we will move

Nothing changes for the games or for the people using the website. The games keep sending events
the same way, and the website keeps its pages and buttons. The change happens behind the scenes:

1. **Set up ClickHouse** on the server next to the app. No limits on how much memory or
   processor it may use yet.
2. **Design the new storage** for events and for the app's own records (games, team members,
   settings, NutBot chats, A/B tests).
3. **Start saving new events into ClickHouse** as well as the old place, so we can compare the
   two while we work.
4. **Copy all existing events** into ClickHouse and check that every game's numbers match,
   day by day.
5. **Rebuild the shared building blocks**: filters, sessions, players and level attempts.
6. **Move the pages over, slowest first**: Games list, Overview, Sessions, Performance and Churn
   risk first, then Levels, Players and Content, then everything else. Each page is checked to
   give the same answers as before and to load in under two seconds.
7. **Move NutBot, the outside-agent tools, exports and A/B tests.**
8. **Switch over for good:** the website reads only from ClickHouse, the old storage and all the
   old shortcut code are removed, and the old data files are deleted. We are not keeping a copy
   or a way back; if something is wrong after the switch, we fix it going forward.
9. **Measure, then set limits:** after about two weeks of normal use we look at how much memory
   and processor ClickHouse really uses, and only then give it fixed limits.

## What to keep in mind

- **It takes time.** Most of the six to eight weeks goes into rewriting each page's calculations
  and proving the answers match. Switching the database itself is the small part.
- **Some numbers may shift slightly** where today's shortcuts were approximate. Every difference
  will be listed and explained before the switch.
- **No way back after the switch.** That was a deliberate choice; it is why every game and every
  page is checked against the old system before switching.
- **Memory on a shared machine.** ClickHouse runs without limits at first. We will keep an eye
  on the server so it does not crowd out other programs, and set limits early if it does.
