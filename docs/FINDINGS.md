# Findings

Every defect this project found by running a reader and comparing its output to
a fact the codebase already held, in the order they were found. Moved out of
`CLAUDE.md` on 2026-08-28 because that file is loaded into every session's
context and had reached 263k characters against a 150k limit — so 43% of the
project's own resume point was silently not being read, which is precisely the
failure mode catalogued below.

**`CLAUDE.md` keeps the state, the decisions, the rules and the open issues.
This file keeps the evidence behind them.** Nothing here is stale; it is
history rather than instruction.

### Three defects one live tick found, and 553 tests did not (2026-08-24)

All from running `service run epl --once` and reading the output. The third had
been shipping since Phase 2.

1. **The board was re-ingested once per market.** `cycle.run` took a single
   market and did ingest+predict+settle for it, so a six-market league fetched
   the same board six times — the live tick exhausted odds-api.io's 100/hour
   allowance inside one turn while the new guard confidently counted 13/hour.
   `cycle.run` now takes a market *list* and ingests once, which is what makes
   the guard's arithmetic true rather than merely plausible.
2. **Markets with no model were recorded as failures.** Section 6's registry
   catalog is deliberately broader than the model factory, and `predict` raises
   `KeyError` on anything without a `MarketDefinition`. Four of six EPL markets
   logged as `failed`, which reads as a broken pipeline rather than a catalog
   entry nothing has been built for. Skipped now, and `service` prints its
   coverage at startup — a loop quietly covering one of five markets looks
   exactly like one covering all five.
3. **`totals` was modelled, backtested on all nine leagues, and registered in
   none of them — so the live loop had never predicted a totals outcome
   anywhere.** The coverage report from fix 2 found it on its first run. Two
   things were missing, both now verified against real data:
   - the registry entry, on all nine leagues. `clv_measurable: true` checked
     against the archive: **198,162 opening and 198,339 closing totals prices**,
     proportionally better covered than h2h's own closing side (613k of 1.39M).
   - **Cloudbet's totals alias in `canonical.py`.** That module's standing rule
     is that only mappings seen in a real payload are listed, and its docstring
     named Cloudbet's totals as *the* example of one not yet seen. It has now
     been seen: `soccer.total_goals/period=ft`, 2,786 quotes, `over`/`under`
     with a 2.5 line among them. Its absence was not cosmetic — Cloudbet was one
     of only three books pricing totals live, so the untranslated third left the
     consensus at two books, below the three-book minimum, and the loop declined
     every totals fixture. **A missing alias read as a market with no
     liquidity.**

Verified after the fix: `predict epl --market totals` returns two priced
outcomes on Fulham v Chelsea, both at negative edge — consistent with every
other measurement here.

A fourth, smaller: **`dashboard.py` was the only CLI in the package not calling
`load_dotenv`**, so the Section 18 dashboard could not reach the database from a
clean shell at all. It raised on the missing DSN before rendering a panel. No
test covers `main`, which is why it survived.

### The 23-hour silence, and the sixth finding a live run produced (2026-08-26)

**The loop ran for 23 hours doing nothing, and every indicator the project has
was correct throughout.** `logs/service.log` carries **243 consecutive
`ConnectionTimeout('connection timeout expired')` lines** from 2026-08-25
16:22 UTC to 2026-08-26 15:28 UTC. The process was alive, the toggle was ON,
the retry loop was working exactly as designed — and the database was down, so
the one thing that could have said so was the heartbeat row it could not write.

**Two things the outage proved, and one it exposed.**

- **Proved: the retry fix from Phase 10 defect 4 works against a real outage.**
  It had only ever been reasoned about. Starting the daemon healed the running
  process without touching it: the very next tick logged **162 h2h outcomes
  across all nine leagues** — the largest Phase A harvest to date, four days of
  weekend fixtures having accumulated inside `predict`'s 72h window. The nine
  the-odds-api requests the guard predicts cost exactly nine (453 -> 444).
- **Proved: `restart: unless-stopped` does its half.** The container was up one
  second after the daemon was, with no intervention.
- **Exposed: nothing starts the daemon.** Phase 10 recorded this as "the gap is
  still half-open" and left it, on the correct reasoning that the Docker
  Desktop autostart toggle is a machine setting outside the repo. The reasoning
  was right and the conclusion was wrong — **the supervisor is in the repo**,
  and it is the natural place to state a dependency the loop has and the
  machine does not:

  ```cmd
  docker info >nul 2>&1 || start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
  ```

  One line in `run-service.cmd`, and **deliberately no wait loop** — `serve`
  already retries every 60 seconds, which is precisely the patience a daemon
  boot needs, so the wait code that would normally follow this line already
  exists one layer down. Verified both ways: a no-op when the daemon is up, and
  it brought the daemon up in 6 seconds when it was down.

**What this does not fix, stated plainly.** A daemon the user quits from the
tray mid-session still stalls the loop until the next logon — the loop heals
itself when Docker returns, but nothing brings Docker back inside a session.
That is a real remaining hole and it is left open on purpose: closing it means
a watcher process whose own liveness is then the unmonitored thing, and the
project already refused a second health table for the same reason. **Leave
Docker Desktop running** is the operating instruction, and it is now the only
one.

**The pattern is six for six.** Every phase run against real odds has found
something no test did. This one is the first found by reading a log rather than
a program's output, and the lesson generalises past Docker: *the failure mode of
a supervised loop is not that it stops, it is that it keeps going*. 243 retries
is what perfect resilience looks like from the inside of a system with nothing
left to talk to.


**Open question, not yet a defect: `totals` logged 0 outcomes on all nine
leagues while `h2h` logged 162, on the same board (2026-08-26 15:30 tick).**
The registry and the Cloudbet alias were both fixed in Phase 6 and verified
live on one fixture, so the market is reaching `predict`. The likely benign
explanation is the three-book minimum — far fewer books price Over/Under than
price h2h, so a board that clears three on h2h can sit below three on totals —
and Phase 6 records exactly that failure shape (a missing alias reading as a
market with no liquidity). **It is recorded as unmeasured rather than
explained**: the per-league `note(s)` counts are in the log but their text is
not, so nothing here distinguishes "below the book minimum" from "not
translated" from "no fixture priced". Deciding it needs one `predict <league>
--market totals` run with the notes read, which costs no provider quota
(`predict` reads stored quotes). Do that before assuming the Phase 6 fix holds
at nine-league scale — it was verified on one fixture in one league.

### The market that was registered, modelled, backtested — and never fetched

**The open question above was settled the same day, and it was a defect.** The
`predict epl --market totals` run the note asked for cost no quota and said it
in one line:

```
only 1 book(s) price the full market, below the 3 needed for a consensus
```

**One book. Not on EPL — anywhere.** Counted across the whole live board:

| market | distinct books |
|---|---|
| `h2h` | **21** (20 from the-odds-api, 1 cloudbet) |
| `soccer.total_goals/period=ft` | **1** (cloudbet) |

The cause was one string in the connector: `DEFAULT_MARKETS = "h2h"`.
**the-odds-api was never asked for totals**, so its twenty books contributed
nothing to the market, and cloudbet's single price sat two short of the three
`predict` requires. Every totals fixture on every league was declined, on every
tick, correctly and silently, since Phase 6 registered the market.

**Phase 6 fixed two of the three things a live market needs and nobody counted
to three.** It added the registry entry and the Cloudbet alias — translatable
and modellable — and verified them live on one fixture. The third requirement
is that a provider be *asked* for the market, and it lives in a different file
from both.

**Why the one live verification passed.** Phase 6 ran while odds-api.io was
still connected, contributing two books. Two plus cloudbet is three: exactly
the minimum, cleared by one. Phase 10 then dropped odds-api.io on a measurement
that was correct and aggregated over the wrong axis — *books contributed*, 2 of
24, against 85% of the quota. Per market it reads differently: 2 of 24 on h2h,
and **2 of 3 on totals**. The drop was right for the reason given and it took
totals from barely-alive to dead, which nothing reported because "below the
book minimum" is a legitimate state the loop is supposed to reach quietly.

**Probed rather than reasoned about, because the fix costs quota:**

| request | credits billed | h2h books | totals books |
|---|---|---|---|
| `markets=h2h` | **1** | 20 | **0** |
| `markets=h2h,totals` | **2** | 20 | **5** |

the-odds-api bills **(regions × markets)** per call, so one extra market
doubles the price of a request, it does not add to it.

**What that cost, stated as a trade and not as a free win.** 500/month over
nine leagues at 2 credits is 27.7 ticks — **one every 26 hours**, against 13.1
at h2h only. The configured interval went 14h → **28h** (463/month, the same
headroom the old config had). Each fixture now gets ~2.7 looks inside
`predict`'s 72h window instead of ~5. Both are above one, so fixtures are not
missed under normal running; the margin against an outage is what narrowed,
which is worth remembering next to the 23-hour outage recorded directly above.

The trade was taken because the alternative is not "totals more slowly" but
**totals never**: Phase A exits on 200 resolved predictions and the market was
producing zero per tick, so no amount of patience reaches the bar.

**Two guards came out of it, and the second is the one that matters.**

- `CREDITS_PER_CALL` in `service.py`, because the rate-limit guard counted HTTP
  *calls* and the provider bills *credits*. It is **derived from the
  connector's own `DEFAULT_REGIONS` and `DEFAULT_MARKETS`**, not restated as a
  literal — a copied `2` would be right the day it was written and wrong the
  first time someone widened the market list, which is the same shape as every
  rate-limit defect this project has already found.
- **A test that reads the interval out of the shipped `run-service.cmd` and
  puts it through the guard `service run` uses.** The two sides of this defect
  lived in different files in different languages, which is exactly why 604
  tests connected them not at all — the cost model was doubled and nothing went
  red. Widen the markets or add a league without slowing the loop and it now
  fails, quoting the quota it would overrun. Verified by reverting the interval
  and watching it fail, then restoring it.

**Verified end to end on the live board.** Nine leagues, one tick: **96 totals
outcomes logged** where every previous tick logged zero, totals now priced by
**6 books**, and the provider's own `x-requests-remaining` fell by exactly 2 per
league — 441 → 423 — which is the number the guard predicts rather than a
number that merely resembles it.

**Seven for seven, and this one has a name.** Every phase run against real odds
has found something no test did. The recurring shape is now explicit: *a market
is live only when the registry, the translator, AND the fetcher all name it,
and each of those is a different file.* Two out of three fails as silence, and
silence is the state this system is best at producing convincingly.

### Phase A counted rows, not observations — found before the first settlement

**Caught with 0 resolved predictions on the board, which is the only comfortable
time to find it.** `status` computed the Phase A resolved count and the
calibration curve as `len(rows)` over the settled prediction log. The log does
not hold one row per outcome:

```
303 prediction rows -> 269 distinct (event, market, outcome)
  249 outcomes appear once
   14 appear twice, 3 three times, 2 five times, 1 SEVEN times
```

**And the duplication is correct.** `predict`'s idempotency key includes the
price, deliberately — an unchanged board must not re-log, but *a line that
moved is new information* and belongs in the observation log. The defect is not
the second row; it is grading on it.

**What that made cadence-dependent.** Phase A exits on 200 resolved predictions
and is graded on calibration. Counting rows means both depend on how often the
loop ticks and how volatile the fixtures were:

| interval | looks per fixture in the 72h window | outcomes needed to reach "200" |
|---|---|---|
| 1h | ~72 | a few dozen |
| 14h (until today) | ~5 | ~40 |
| 28h (today) | ~2.7 | ~74 |

Today's cadence change would therefore have *halved the apparent rate of Phase A
progress* while the system observed exactly as much. Inflation today is only
1.13× because the loop is young and was down for 23 hours; it grows with uptime,
which means the number would have looked most trustworthy right before it was
worst.

**This is the idempotency defect from Phase 3 in its surviving half.** That fix
stopped an *unchanged* board from re-logging, and CLAUDE.md recorded the bar as
no longer reachable by polling harder. It is — just via price movement instead
of identical rows, and a line moves on most ticks.

**Calibration was the worse half.** Weighting each outcome by how many times its
price moved builds the curve preferentially out of volatile fixtures. Phase A's
exit is graded on calibration, so the sample that decides promotion was being
selected on a property of the market rather than of the model.

**The fix is one helper used twice, and the line it does not cross is the
point.** `first_observation_per_outcome` collapses the log to one row per
outcome for the resolved count, the hit rate and calibration. **ROI does not use
it**: two stakes on one outcome at two prices are two bets with two real
outcomes for the bankroll, not one observed twice. Calibration and money part
company here, which is the Section 18 separation the dashboard already insists
on, arriving one layer lower.

**Earliest observation, not newest**, and both were defensible. The earliest is
the prediction the system would have acted on; the newest sits closest to
kickoff with the best-informed consensus behind it and would flatter the exact
calibration number Phase A is graded on. `dashboard` picks the newest for live
recommendations because it is answering a different question — which price is
still available to take. Recorded here as a decision, reversible in one line.

**`gate.py` already had this right**, which is worth noting rather than
glossing: Section 19 counts `bets=len(staked)` (every stake is a bet) and
`distinct_events` separately, so the promotion gate never conflated the two.
Only the Phase A bar did.

**One test was passing on nothing.** `[settled(...)] * 100` repeats a single
dict object 100 times, so the suite's "200 predictions" case was one prediction
referenced 200 times and the old row count read it as 200. It went green
throughout. Fixtures now build a distinct event per call, which is what those
tests always meant.

### When Phase A actually exits, measured rather than hoped

**Nobody had computed this, and the honest counting fix above is what made it
computable.** While "200 resolved" counted rows it was a function of cadence;
now that it counts observations it is a function of fixtures, and fixtures can
be measured.

Two inputs, both measured, neither assumed:

1. **Fixtures per active week per league**, from three seasons of
   `match_results` (weeks with no fixture excluded, so this is the in-season
   pace and not an annual average dragged down by the summer).
2. **The conversion rate from fixture to prediction**, from the live board:
   of 79 fixtures inside `predict`'s 72h window, **54 were predicted on h2h
   (68%) and 48 on totals (61%)**. The rest are declined, correctly — below the
   three-book minimum, or missing a feature. A projection assuming every
   fixture yields a full set of outcomes would be optimistic by half again.

Phase A needs 200 resolved observations, at 3 outcomes per h2h fixture and 2
per totals fixture:

| league | fixtures/week | weeks to 200 · h2h | weeks to 200 · totals |
|---|---|---|---|
| efl_champ | 15.6 | **7** | 11 |
| efl_league_one | 14.0 | 8 | 12 |
| efl_league_two | 14.0 | 8 | 12 |
| epl | 10.4 | 10 | 16 |
| la_liga | 10.4 | 10 | 16 |
| serie_a | 10.3 | 10 | 16 |
| bundesliga | 9.1 | 11 | 18 |
| ligue_1 | 9.0 | 11 | 19 |
| scottish_prem | 6.5 | 16 | **26** |

**So the first market can reach the Phase B decision around mid-October 2026,
and the last one not until roughly March 2027.** The 14-day minimum is already
nearly met and is not the binding constraint anywhere; volume is.

**Four things this projection does not include, all of which push right:**

- **Outages.** The loop lost 23 hours on its second day. At a 28-hour cadence a
  lost day is a lost tick, and a fixture that falls out of the 72h window
  between two ticks is never predicted at all.
- **Winter breaks.** Bundesliga and Ligue 1 stop for several weeks; the table
  treats every week as an active one.
- **Settlement lag.** These are weeks to *observe* 200, not to have 200
  *resolved* — a fixture predicted 72h out settles days later.
- **Phase A exit is not automatic.** Volume and 14 days are two of three bars;
  the third is calibration, which is graded and can hold a market indefinitely.

**What it changes.** It puts a number on a question the project has been
carrying implicitly — *is the loop going to produce anything, and when* — and
the number is months, not weeks, which is worth knowing before spending on
anything that assumes sooner. It also makes the cadence decision legible: the
14h → 28h change bought totals its existence and cost nothing here, because at
2.7 looks per fixture the loop still sees every fixture it would have seen at 5.

**And it re-ranks scottish_prem.** 26 weeks for its totals market is most of a
season for one league/market pair, on a league that also could not be
backtested on Asian handicap (379 rows against a 5-fold walk-forward) and has
the worst CLV of the nine (-0.0057, the only negative). If anything is ever
dropped to buy quota back, the measurement now says which.

**Correction, same day: the 68%/61% conversion is a LOWER BOUND, not a point
estimate, so the table above is a pessimistic bound and not a forecast.** The
snapshot was taken on a Wednesday, when **75 of the 79 fixtures in the window
were 48-72 hours from kickoff** — the point at which books are least likely to
have opened a market. A fixture unpriced at 70h is not lost; at a 28-hour
cadence it gets looked at again around 44h and 16h out, by which time more
books have priced it.

Split by time to kickoff, the direction is right and the sample is far too
small to lean on:

| to kickoff | fixtures | with a 3-book consensus |
|---|---|---|
| 0-24h | 1 | 100% |
| 24-48h | 3 | 67% |
| 48-72h | 75 | 69% |

**And the obvious better measurement is currently unavailable, which is worth
saying rather than substituting something weaker.** Of 32 fixtures that kicked
off in the last four days, only 3 were ever predicted — 9%, which looks
catastrophic and measures the 23-hour outage, not the pipeline: the loop ticked
twice on 2026-08-25 and not again until 2026-08-26 15:30, so most of those
fixtures passed through the whole 72h window with no tick inside it.

**So: the projection stands as a bound with the direction of its error known.**
Real Phase A exits are at or before those weeks, not after them, on the
conversion axis alone — while outages, winter breaks and settlement lag all
push the other way. **One uninterrupted week of ticking settles it**, and that
is the first thing worth re-measuring rather than re-deriving.

### Two defects the dashboard showed the moment it was run against real data

Running `dashboard epl` once, after totals came alive, printed both.

**1. It was recommending matches that had already been played.**
`epl:2026-08-24:fulham:chelsea` and `epl:2026-08-23:newcastleunited:liverpool`
were ranked as live candidates on 2026-08-26, complete with edges and prices.

The cause is one query answering two questions. `open_predictions` means *no
settlement yet* — and a match played two days ago whose result the archive has
not published is unsettled. That is exactly right for settling and exactly
wrong for recommending. The two questions shared a query and not an answer.

`picks_from_open` now refuses a fixture whose kickoff has passed, and **an
unknown kickoff is dropped too rather than assumed live**: recommending a bet is
the one place in this system where a guess costs money, and an absent timestamp
is not evidence a match has not started.

**2. `stale after 3.0 h` — the watchdog defect from Phase 10, in a second
place.** Phase 10 found `status` hardcoding an hourly staleness bound and
condemning a 14-hourly loop as DEAD on every check. The fix was a `--interval`
flag, and CLAUDE.md gained an instruction: *pass `--interval` when you check
it*. `dashboard` was written without the flag, so it used the hourly default
and would have reported this loop **DEAD for roughly 90% of every 28-hour
cycle** — RUNNING only in the three hours after a tick.

**The second occurrence is the more useful one, because it condemns the first
fix.** An instruction telling a human to remember a number is not a fix; it is
a deferral, and the run where the number is forgotten is the run that lies.
There was no way for `dashboard` to be right, because the loop's cadence lived
in a shell script it never reads.

So the cadence is now `service.CONFIGURED_INTERVAL_SECONDS`, in the module that
also holds the quota guard that constrains it and the health readers that
report against it. **`run-service.cmd` passes no `--interval` at all** — the
code owns the number, `--interval` overrides it for one-offs, and two tests
pin it: one that the constant still pays for the registered leagues and
markets, and one that the supervisor has not grown its own copy.

`status` with no arguments now reads a five-hour-old tick as RUNNING, which is
the whole point: the bare invocation is the one a human types.

**Both were found by running one command and reading it.** That is now six
defects in two days from live output, against a suite that was green for all
of them — and the shape repeats: every one was a component being correct about
a question slightly different from the one being asked of it.

### The audit trail had one of the two refusals it claims (2026-08-26)

`champion review` reported **one** quarantined challenger while this file
records **two** La Liga totals refusals. The database agreed with the command:
one row in `overfit_suspects`, zero in `model_versions`.

**The code is right and the claim was wrong.** `retrain` writes nothing without
`--apply` — deliberately, and for a reason worth keeping: `attempt` is
`1 + count_quarantines(...)`, and retirement takes three, so recording every
exploratory dry run would walk a challenger toward retirement on curiosity
rather than on evidence. The priced-era challenger (`--window 2800`) was run as
a dry run on 2026-08-25, written up here, and never persisted.

So the gap was between the prose and the log, which is the more embarrassing
direction: **this file was the only record that a refusal had happened.**

Re-run with `--apply`, and it reproduces to the digit — 0.6760 against the
champion's 0.6783, 95% CI **[−0.0049, +0.0006]** over the same 1,566 validation
rows. Both refusals are now on the log, with the second dated 2026-08-26 rather
than the 08-25 it was first decided on.

**The gotcha, recorded because it will be hit again:** a `champion retrain` run
that reads like a decision — it prints QUARANTINED and explains itself — leaves
no trace at all without `--apply`. The word in the output is "recorded." and its
absence is the only difference.

**And `model_versions` is still empty**, which is correct rather than missing: no
challenger has ever been promoted, so there has never been a version transition
to record. The two entries in the quarantine log are the whole history, and both
are refusals.


### Section 16 was built, tested, and had no caller

`explain.py` — Phase 5's exact-SHAP-without-shap module — was reached by
nothing. No CLI, no import outside its own tests. The only mention of it in the
package was `dashboard.py`'s docstring claiming to compose it. Section 16 asks
that every pick get plain-language reasoning; no pick got one.

**Why it sat unreached is the useful part: every caller that wanted it was the
wrong caller.** The maths needs four things at once — the fitted pipeline, the
feature row, the column order and the class index — and `dashboard` has none of
them. It reads stored prediction rows, so wiring it there means retraining a
model per market to produce a sentence.

`predict` holds all four already, at the moment it predicts. So `--explain`
lives there, costs no retraining and no schema column, and is **opt-in**: the
service logs a note count, and 96 sentences a tick would bury the notes that
report a problem.

```
$ predict epl --dry-run --explain
Model puts Away at 61.0%, mainly because of the cross-book consensus leaning
to the away side, despite ratings that favour the away side outright.
```

**And it immediately earned its place.** The first run printed *"Model puts
Draw at 63.9%, mainly because of a well-rested away side"* — a nonsense number
driven by a rest-days feature, on a fixture where everything else was imputed.
Chasing it found the alias defect above, which had been costing eight leagues
every fixture for as long as they have been registered.
### Eight leagues were splitting every fixture in two, and the guard for it was a docstring

**The biggest defect found so far, and it was found by reading a plain-English
explanation.** Section 16's `explain` — itself unreached, see below — produced
"Model puts Draw at 63.9%, mainly because of a well-rested away side" for a
Coventry fixture. Chasing why the draw was so high led here.

**`epl` was the only league with a `team_aliases` block.** The other eight had
none at all, so cloudbet's spelling and the-odds-api's spelling of one club
produced two different `event_key`s for one fixture:

```
bundesliga:2026-08-29:fsvmainz05:scpaderborn     20 books  (the_odds_api)
bundesliga:2026-08-29:fsvmainz:scpaderborn07      1 book   (cloudbet)
```

Same kickoff, same match. **65 fixtures across eight leagues, and 65 book prices
that never reached a consensus** — because `predict` de-vigs whichever half it
reads and never sees the other.

**Two distinct failure modes, and the second is the worse one.**

| mode | what it costs | how visible |
|---|---|---|
| **Split**: two live keys for one fixture | book prices dropped from the consensus | two rows, if you look |
| **Archive mismatch**: a live key the archive will never produce | **settlement** — the result arrives under another key, the join finds nothing, and the prediction stays open forever | nothing at all |

Phase A exits on *resolved* predictions. A market in mode 2 can be observed
indefinitely and never resolve one.

**`reconcile` could not see either, and its own docstring describes both.** It
asks whether each stored key rebuilds to *itself* — a question about one row —
and both halves of a split answer correctly, each internally consistent with an
alias map that has no entry for either name. It reported "nothing to reconcile"
on all nine leagues while this was happening.

**And the guard for mode 2 was named in a docstring and never written.**
`registry.canonical_team` says: *"the cost of that is a possible split
event_key, which `unresolved_team_names` is there to surface."* `grep` finds
that name once, in that sentence. The function did not exist. It does now.

**What was applied, and what deliberately was not.** Canonical is always the
spelling the **archive** uses — the archive is the large immutable side, and
making the live spelling canonical would strand every backfilled row. Aliases
were generated from the database, never typed:

| | applied | left for a human |
|---|---|---|
| split pairs (both spellings seen live, same kickoff) | 53 | 12 (neither spelling in the archive) |
| archive mismatches | 82 (archive name **plus a suffix**) | 35 (match only at the END) |

**The 35 are refused for a reason one live example proves.** `espanyolbarcelona`
contains `barcelona`, and **Espanyol is not Barcelona**. `AC Milan` over `milan`
is the same string shape and is correct. Nothing distinguishes them but
knowing football, so the report names them and suggests nothing — merging two
clubs under one identity is silent, permanent, and would corrupt every row
after it.

**Verified live, not asserted.** One ingest each:

- Scottish Premiership: **9 of 11** split fixtures merged onto one key, 16-18
  books where they had been 15+1.
- Bundesliga: Bayern v Stuttgart and Köln v Hoffenheim went to **21 books** from
  20+1. The two still split are Elversberg and Paderborn — promoted clubs the
  archive does not carry, which is precisely the category the tool refused to
  guess at.

**Three things this corrects in the numbers above.**

1. **The 68% fixture-to-prediction conversion was measuring phantoms.** The
   cloudbet-only half of a split is an event with one book, counted as a
   fixture that failed to convert. Bundesliga's "10 fixtures, 6 predicted" was
   6 real fixtures and 4 phantoms — 100%, not 60%. The Phase A projection is
   more pessimistic than stated, again.
2. **`reconcile` reporting "nothing to reconcile" on 2026-08-26** — recorded
   earlier the same day — was true and meaningless.
3. **Coventry City is the only live EPL club with no archive counterpart.**
   Promoted for 2026/27; football-data spells it `coventry` (644 efl_champ rows
   under that slug), the board says `Coventry City`. Every prediction on their
   season would have failed to settle.

**The pattern, now stated as a rule.** Three times today the component that
would have caught a defect turned out not to run: the fetcher never asked for
`totals`, `explain` had no caller, `unresolved_team_names` was a sentence. **A
guard that is described but not invoked is indistinguishable from a guard that
found nothing** — and this codebase writes such good docstrings that the
description reads like evidence.

### Phase A could never have exited, because nothing loaded this season's results

**The single most consequential defect found so far.** `settle` reads
`match_results`. Nothing writes `match_results` except `backfill`, which is a
manual command. So on 2026-08-26, with the loop running and 303 predictions
logged:

```
match_results, every league:  latest result 2026-05-24
rows for the 2026/27 season:  0
predictions settled:          0
```

The archive stopped at the end of last season, the loop had been predicting
2026/27 fixtures since it started, and **every prediction was open and would
have stayed open forever, on every league.** Phase A's exit was not slow. It
was unreachable, and the progress bar said `0%` in a way that read like
patience.

**The data was there the whole time.** football-data publishes the in-progress
season under the same URL scheme — probed, not assumed: `2627/E0.csv` returned
200 with 10 rows through 2026-08-24. One command per league loaded **130
results across eight leagues** (Bundesliga's file is reachable and empty; the
league has not kicked off).

**First settlements in the project's history, immediately:**

```
Settlement — epl, h2h
  settled  20  (won 8, lost 12, void 0)
  pending   9  (no published result yet)
```

**And those 20 rows are 6 observations, which is today's other fix proving
itself on live data hours after it was written.** `status` reads:

```
  Phase A progress 3%  (needs 14d and 200 resolved)
  settled          6
  hit rate         33.3%
  calibration      0.0351
```

Before the row-versus-observation fix that would have read **20 of 200** — a
3.3× inflation of Phase A's own exit bar, on the very first settlement batch.
The fix landed before any number depended on it by a matter of hours, which is
luck, not process.

**The durable fix is one step in the cycle, and its position is the point.**
`cycle` now runs **backfill → ingest → predict → settle**, refreshing the
current season *before* settling so a fixture that finished since the last tick
resolves on this one. `current_season()` derives the code from the date (July
is the boundary: 2026-07-01 onward is `2627`), so nobody has to remember to
bump it in July.

It costs nothing worth counting: football-data is a static CSV per league
season, no key, no measured quota, and the season store is idempotent.

**A season that publishes nothing is not a failed step.** Bundesliga's 2026/27
file is reachable and empty because the league has not started. Reporting that
as a failure would make a healthy tick read as broken every week until it does
— the same mistake as the "markets with no model were recorded as failures"
defect from Phase 6, which is now three occurrences of one shape.

**Why this went unnoticed for so long is worth stating.** Every component was
correct. `backfill` works. `settle` works — it correctly reports "no published
result yet", which is a true statement about a database nobody was filling.
`status` correctly showed 0 resolved. The defect lived in the space between
them, where a step that nothing runs is indistinguishable from a step that
found nothing to do.

### An error page parsed as an empty season

Found immediately after the settlement fix above, and it would have quietly
undone that fix for one league.

Backfilling the 2026/27 Bundesliga printed `parsed 0 results / 0 price rows`
and `stored season 2627`. The league has not kicked off, so that looked exactly
right. It was not:

```
GET .../mmz4281/2627/D1.csv
  -> HTTP 300 Multiple Choices, content-type text/html, 19 lines of HTML
```

**The guard was `status_code >= 400`, and 300 walked under it.** `parse_csv`
read an Apache content-negotiation error page, found no data rows, and returned
an empty archive — so a file that does not exist was recorded as a season that
happened and contained no football. Bundesliga's predictions would never have
settled, every tick would have reported success, and the comment directly above
the bound already said why that mattered: *"a 404 means that league-season does
not exist, which is a different fact from 'the season had no matches'."* The
distinction was written down and the number was wrong.

**Two guards, because status alone is not proof of a CSV.** Only 200 is
accepted, and the first line must carry a column the publisher actually writes
(`Div`, `Date`, `HomeTeam`). A 200 serving a maintenance page is the same defect
wearing a better status code.

**And the fix needed a third state, or it would have replaced one wrong report
with another.** `SeasonNotPublished` is raised for 300 and 404 and is *not* a
failure: the league has not started, which calls for patience rather than
attention, and a `backfill` step that goes red every day until September would
be ignored by the time it meant something. `backfill` records it as `skipped`
and exits zero. A 500 stays a failure, and there is a test asserting it does not
become the gentler state.

```
-> 2627 D1 (.../2627/D1.csv)
   not published yet: ... (HTTP 300)
```

**And the exit code then told the same lie one layer up.** `backfill` returned
pass/fail, so `cycle` had to pick a neighbour for the middle state and picked
the wrong one — Bundesliga logged `season 2627 refreshed` on every tick for a
season that does not exist. `BackfillOutcome` carries the three states instead,
and the step now reads `stored 2627` for EPL and `2627 not published yet` for
Bundesliga, both green and neither claiming work that did not happen. **A
three-state fact squeezed through a two-state return is a two-state fact
again**, which is the same lesson `Criterion.met` and `Breaker.tripped` already
carry.

**Three states, and the middle one is the whole point:** the provider is broken
/ this season has not started / the season had no matches. Only the third is a
claim about football, and before this the code could only say the third.

### Two numbers for one metric, on one screen

The first dashboard run after settlements existed printed both of these:

```
PHASE STATUS      epl/h2h  Phase A   6 settled
RAW HIT RATE      epl/h2h  20 bets   8 won  12 lost   40.0%
```

and `status epl` said **33.3%**. Three panels, two answers, one metric.

`_standing` counted raw settled rows while everything else had moved to
observations. `predict` re-logs an outcome whenever its price moves, so 20 rows
were 6 outcomes — and a winning outcome observed seven times counted seven wins.

**This module's own docstring forbids exactly this**: it composes existing
renderers "because a dashboard computing ROI its own way would eventually
disagree with the gate that promotes on it, and then the interesting question is
which one is lying." The rule was stated, and one panel did not follow it.

`_standing` now calls `status.first_observation_per_outcome`, so counts come
from observations and **money still comes from rows** — two stakes on one
outcome at two prices are two real bets for the bankroll. Both panels now read
6 and 33.3%.

**And four dashboard tests were passing on one dict.** `[_row(...)] * 18`
repeats a single object eighteen times, so the suite's "18 wins at 1.05" case
was one win referenced eighteen times, which the old row count read as
eighteen. Sixteen such fixtures were rewritten to real calls. That is the second
test file today with this defect, and the pattern is worth naming: **a fixture
built with list multiplication cannot exercise anything that deduplicates.**

### Section 4's outlier gate had never run, and running it found the trap it was warned about

**Swept for other modules with no caller after `explain` turned out to have
none.** Every module now has a caller or a CLI — but two *functions* did not:
`validation.check_price_shift` and `validation.scrape_failure`, both written,
both tested, neither invoked anywhere in the package.

`scrape_failure` is defensible: nothing in this system scrapes yet, so a
constructor with no caller is correct. **`check_price_shift` is Section 4's
outlier gate on price updates, its docstring says "applied at ingestion", and
it was applied nowhere.** The suspect log confirmed it — 8 issues in total,
`stale` and `superseded_event_key`, and **zero `outlier_shift` rows ever**.

Everything else was already there: `data_validation_log` exists,
`log_validation_issues` writes to it, `ingest` calls it for the other two
checks. Only the gate itself was missing from the chain.

**Wired at ingestion, comparing a selection against its own previous
observation at the same book** — one book changing its mind, not the spread
between two books. It flags and never filters, because a big genuine move is
what a real injury looks like and the quote is stored either way.

**The first live run logged 42 issues on one league, and all 42 were wrong.**

```
soccer.asian_handicap/period=ft/home at cloudbet: price moved 73% (1.39 -> 2.4)
soccer.asian_handicap_period_first_half/period=1h/home: moved 99% (1.28 -> 2.55)
```

Those are not price moves. They are **line** moves — `-2.0` to `-2.25` — and
the query partitioned on outcome name without `point`, so two different bets
were read as one bet collapsing. **This project had already written the warning
down**, about the archive, in the Asian handicap work: *"flattening by outcome
name would let a close at −2.25 overwrite an open at −2, which is two different
questions under one name."* The lesson was recorded and then repeated one layer
away.

With `point` in the partition the same league reports **21 real price changes,
none of them beyond the threshold, and zero issues** — which is the honest
answer for a quiet afternoon.

Three tests pin it against the real database, including the one that would
otherwise be silently wrong: **`point` is NULL for h2h, and NULL never equals
NULL in SQL**, so a naive equality join would have excluded every headline
market from the gate while looking correct.

**The 42 phantom rows remain in `data_validation_log`.** Deleting from the
suspect log is the user's call, as the duplicate Phase A rows are.

*(Corrected 2026-08-28: this used to say the table "is append-only by trigger".
It is not, and must not be — every sibling log has that trigger and this one
deliberately does not, because `reviewed_at` is meant to be set later. The
schema says so in a comment directly above the index that reads it. Verified
against the running database: nine declared triggers, nine installed,
propagating to hypertable chunks, and none on this table. Both halves are now
pinned by a test, because an absence that is correct reads exactly like one
that is not.)* They are identifiable by `reason='outlier_shift' AND
logged_at < '2026-08-26 17:04'`.

**And one self-inflicted defect worth recording, because it nearly shipped.**
The comment explaining the fix contained a `%` sign, psycopg read it as a
parameter placeholder, and `ingest` began failing after fetching but before
storing. It was caught by running the thing rather than by the suite — the
tests did not cover this query path yet, which is exactly why they do now.

### The model trained on one set of team names and predicted on another

**The deepest defect of the day, and it was reached by pulling on a note that
said "a team has no form history."** La Liga was flagging seven upcoming
fixtures that way. The clubs were Real Sociedad, Espanyol, Alavés, Levante,
Racing Santander — none of them new.

The tell was on a single fixture:

```
la_liga:2026-08-28:alavés:villarreal      played away = 762
la_liga:2026-08-28:deportivoalaves:villarrealcf   played away = 0
```

Same club, same afternoon, two spellings, and one of them has no history at all.

**`upcoming_features` looked up `state[fixture["home_team"]]`.** `state` is
keyed by the **archive's** team names — `_accumulate` walks `match_results`,
and `backfill` resolves those through the registry on the way in. A live
fixture carries the **provider's** name, which Section 3 stores verbatim on
purpose. The two are different strings for roughly half the clubs in Europe,
and the state map defaults, so the mismatch returned an empty history rather
than raising.

**So the model trained on Elo and form, and served predictions with both at
their defaults, for every club the archive abbreviates.** Atlético Madrid,
Athletic Bilbao, Inter Milan, Eintracht Frankfurt, Mönchengladbach, PSG,
Sheffield United, QPR. This is the same train/serve skew Phase 3 found in the
book-population features — *"the consensus level was correct; what broke were
the features describing the book population around it"* — arriving a second
time on the non-price half, and this time it made the features not wrong but
absent.

**The alias layer already knew the answer. Nothing was asking it here.**
`upcoming_features` now takes a `team_alias` callable, exactly as
`football_data.fetch_season` already did, and `predict` passes the league's
`canonical_team`.

| league | fixtures flagged "no form history" | after |
|---|---|---|
| la_liga | 7 | **1** |
| bundesliga | 7 | **3** |
| serie_a | 1 | **0** |
| epl | 1 | 1 |

Every remaining one is genuine: Elversberg (promoted, no Bundesliga past) and
Coventry City (promoted, no EPL past).

**Two prerequisites had to land first, which is why this was the last thing
found rather than the first.** The clubs had to be *matched* to their archive
spellings at all — 42 of them across eight leagues, and football-data
abbreviates far past what any string comparison reaches (`athmadrid`,
`espanol`, `mgladbach`, `einfrankfurt`, `parissg`, `bristolrvs`). Those were
read off each league's archive vocabulary and written into the registry, taking
teams-with-no-archive-history from **42 to 2**. Only then did the remaining
"no form history" notes become small enough to be worth reading — and they
pointed at the lookup rather than at the data.

**And the false positive that guarded itself.** `espanyolbarcelona` matches
`barcelona` by containment, and the report refused to suggest it because Espanyol
is not Barcelona. The archive's actual spelling turned out to be `espanol` — so
the refusal was not caution, it was correct, and an automated apply would have
merged two clubs permanently.
### The alias fix cost 73% of the h2h board, and the verification measured the wrong thing (2026-08-27)

**The largest single regression this project has produced, and it was shipped
by the fix directly above it.** Merging eight leagues' split fixtures onto one
`event_key` was verified by counting books on the key - Bundesliga's Bayern v
Stuttgart went to 21 books from 20+1, Scottish Premiership merged 9 of 11.
Every one of those counts was true. `predict` then threw 20 of the 21 away.

**Merging rewrites the EVENT's team names. It does not rewrite the quote's
`outcome_name`, and Section 3 stores that verbatim on purpose.** So an event
now reads `Wolves`/`Stoke` while the-odds-api's own quotes on it still say
`Wolverhampton Wanderers`/`Stoke City`. `canonical_selection` slug-compares the
two, fails, and both team outcomes of all 20 books become translation failures.
Only `Draw` survives - so **no the-odds-api book prices the FULL market**, the
fixture falls to cloudbet's single price, and it is declined below the
three-book minimum. Correctly, and silently.

**The arithmetic was the tell, and it was sitting in the notes.** 20 books x 2
team outcomes = the `40 quote(s) could not be translated` printed against every
affected fixture, with `20` on the ten-book ones. It was next to
`only 1 book(s) price the full market` in the same list, on the same fixture,
and nothing connected them because the service log prints `N note(s)`.

**Measured on the live board, not argued:**

| | |
|---|---|
| live fixtures priced by the-odds-api on h2h | 130 |
| of which the team outcomes could not translate | **79 (61%)** |
| h2h outcomes logged, 2026-08-26 19:18 tick | **192** |
| h2h outcomes logged, 2026-08-27 03:34 tick | **51** |

Per league on the 03:34 tick: **la_liga 0, bundesliga 0, efl_league_two 0**,
efl_champ 6 of a possible 36, efl_league_one 3 of 27. Three leagues observed
nothing at all on their headline market and the tick logged `success`.

**The fix is yesterday's fix one layer over.** `canonical_selection` now takes
the league's alias map, exactly as `upcoming_features` was given it hours
earlier for the same reason - the archive spells a club one way and the live
board another. Both sides are resolved rather than only the outcome, so an
event row written before its league had aliases matches too; `canonical_team`
is idempotent on a name it already knows.

**Verified, and the recovery cost no quota.** `predict` reads *stored* quotes,
so the nine leagues were simply re-predicted against the board the 03:34 tick
had already paid for: **147 h2h observations recovered**, 198 computed against
51 already logged, the difference landing exactly - which is also the
idempotency key proving itself on live data.

| | before | after |
|---|---|---|
| efl_champ h2h | 6 | **36** |
| la_liga h2h | 0 | **21** |
| bundesliga h2h | 0 | **21** |
| efl_league_two h2h | 0 | **36** |

**The lesson is about the verification, not the code.** The alias work was
verified by measuring books-on-the-key, which is what changed, rather than
predictions-produced, which is what mattered. That is the project's recurring
shape stated one notch sharper: *a component being correct about a question
slightly different from the one being asked* - and here the component was the
verification itself.

**And it re-dates every h2h number the loop has produced.** Everything logged
between the aliases landing and this fix is a board missing its widest
provider on the leagues where the spellings differ.

### A restart inside the cadence spent a tick the quota never budgeted

Found while reading the log at the top of the same session. `serve` ticked as
its first act, unconditionally - right after an outage, wrong after a restart,
and **a restart is the normal case here**: the supervisor starts the loop at
every logon. On a machine switched off overnight the effective cadence was
"once per logon" and not the interval at all.

**This is Phase 10's third defect from the other side.** There the loop passed
an hourly bar and overran a monthly cap. Here it passes the monthly bar and
overruns it anyway, because the guard budgets
`requests_per_tick * month / interval` against a divisor nothing enforces.

Measured from the log's own `loop:` banners rather than reasoned about:
**eleven `serve` starts in two days**, the-odds-api quota **470 -> 319**. The
budget for that span at a 28-hour cadence is about 31 credits. Some of those
starts were deliberate verification runs during development; the mechanism is
what makes it structural from here, and the deployment is a Startup-folder
shim.

`_seconds_until_due` reads the same row the watchdog does, and only `success`
rows count - the skipped heartbeat this gate itself writes must not postpone
the next tick. Three details that are decisions:

- **It waits out the REMAINDER, not a fresh interval.** Sleeping a full
  interval after a skip drifts the loop to up to twice its cadence, which is
  the opposite overrun.
- **`--once` never waits.** It is a human asking on purpose, and the documented
  way to verify a fix against the live board.
- **The skip writes a `skipped` heartbeat**, for the reason the autopilot pause
  writes one.

Verified live: the restart that picked up both of today's fixes logged
`skipped  no tick: within cadence, next due in 27.6 h` and left
`quota remaining: 319` untouched.

**And two existing tests had to be told the loop now reads one more row.**
Without that the 500-consecutive-failing-ticks test fails on the gate instead
of on the tick - it would have passed while measuring the wrong failure, which
is the same sentence as the paragraph above it.

### The conversion rate was measuring residue, and Phase A is a third closer than the projection says

**The projection's widest error bar has been measured, and it was wrong in the
optimistic direction for once.** CLAUDE.md's Phase A table divides by a
fixture-to-prediction conversion of **68% on h2h and 61% on totals**, taken
from a Wednesday snapshot, with a note that it was probably measuring
phantoms. It was. Measured today against the live board, with the outcome-alias
defect fixed:

| | h2h | totals |
|---|---|---|
| "upcoming fixtures" in the 72h window | 160 | 160 |
| of those, with a quote in the last 6 hours | **67** | **67** |
| priced by 3+ books, so predicted on | **66** | **60** |
| conversion, on real fixtures | **99%** | **90%** |

**93 of the 160 are superseded event keys**, and `reconcile` names them exactly
- 19 on efl_champ against 19 stale, and so on for every league. They are
residue from before the aliases: no provider has written to them since
2026-08-26, they can never be predicted on, and they sit in
`load_upcoming_fixtures` looking like fixtures that failed to convert. The
old 68% was 66 real conversions divided by 160 keys.

**The one h2h fixture that does not convert is Elversberg**, which is the
promoted club with no archive counterpart, already open below. Bundesliga
totals is the one weak cell (3 of 8) and is a real gap rather than residue -
far fewer books price Over/Under there.

**Revised, on the same measured fixture rates and the same 200-observation
bar:**

| league | fixtures/week | weeks to 200 - h2h | weeks to 200 - totals |
|---|---|---|---|
| efl_champ | 15.6 | 7 -> **5** | 11 -> **8** |
| efl_league_one | 14.0 | 8 -> **5** | 12 -> **8** |
| efl_league_two | 14.0 | 8 -> **5** | 12 -> **8** |
| epl | 10.4 | 10 -> **7** | 16 -> **11** |
| la_liga | 10.4 | 10 -> **7** | 16 -> **11** |
| serie_a | 10.3 | 10 -> **7** | 16 -> **11** |
| bundesliga | 9.1 | 11 -> **8** | 18 -> **13** |
| ligue_1 | 9.0 | 11 -> **8** | 19 -> **13** |
| scottish_prem | 6.5 | 16 -> **11** | 26 -> **18** |

**So the first Phase B decision moves from mid-October to around the start of
October 2026, and the last from roughly March 2027 to early January.** Every
caveat on the original still stands and still pushes right: outages, winter
breaks, settlement lag, and the fact that calibration can hold a market in
Phase A regardless of volume. This is one board on one day, as the 68% was -
the difference is that its denominator is now the fixtures that exist.

**And it sharpens the case for quarantining the residue**, which is the user's
call and is recorded below rather than taken. 93 dead keys are not just noise
in a projection: every one of them produces a `no live price within the age
bound, skipped` note on every tick, and on efl_champ that was 19 such notes
burying the one line that said `only 1 book(s) price the full market` - the
line that would have found this morning's regression a day earlier.

### One fixture, several identities, several recommendations

**Third occurrence today of the same root, and the third module to key on an
identity the alias layer had changed under it.** Running `dashboard` once
printed Section 15's "best bets right now" list with six duplicates in its top
ten:

```
ligue_1:2026-08-28:lille:parissaintgermain Away  1.78  +8.4%
ligue_1:2026-08-28:lille:parissg           Away  1.76  +8.5%
la_liga:2026-08-27:barcelona:athleticbilbao Home 1.30  +7.7%
la_liga:2026-08-27:barcelona:athbilbao      Home 1.28  +5.8%
```

plus Racing Santander v Elche under **three** keys, and two efl_champ fixtures
under keys nothing has written to since 2026-08-26.

**`picks_from_open` already had the rule and already stated it**: "one outcome
observed many times is one candidate, at the newest price... otherwise a single
fixture fills a best-bets list with copies of itself at prices no longer on
offer." It keys on the **stored** `event_key`, which was one-per-fixture until
the aliases landed. A prediction logged before an alias stays open under the
superseded key, so the same defect arrived through a second identity rather
than a second tick.

`resolve_event_key` maps a row to the key its fixture carries today, via
`reconcile.rebuild_key` - the same question `reconcile` asks of every stored
event. `open_predictions` now returns the team names to rebuild from; it was
already joining `events`.

**Recency decides, not edge.** The stale Lille key showed the *larger* number
(+8.4% at 1.78 against +8.5%... and Santander's stale copy +6.2% against
+4.9%), so ranking on edge would systematically prefer whichever copy had been
priced longest ago. Two candidates left the visible list entirely once
deduplicated, which is the correct answer: their real price is not where the
stale one said.

**And one thing this run confirmed rather than broke.** `epl:2026-08-29:
coventrycity:hullcity` is settleable: yesterday's current-season backfill has
already loaded `Arsenal v Coventry City, 2026-08-21` into `match_results`, and
the epl alias resolves football-data's `Coventry` to the live board's
`Coventry City`. That is the *reverse* of this project's usual direction -
canonical is normally the archive's spelling - and it is right here precisely
because the epl archive has no Coventry rows to be canonical with. CLAUDE.md
listed "every prediction on their season would have failed to settle" as the
open risk; it is closed, and closed by a check rather than by assumption.

### What the residue actually costs, measured before deciding what to do with it

**`reconcile` reported the residue and never reported its price.** The
superseded keys are not only noise in a fixture count: `settle` joins
`match_results` on `event_key` and the archive publishes under the CANONICAL
key, so **every prediction logged against a superseded key waits forever for a
result that arrives under a different name.**

```
284 of 735 prediction rows (39%) are stranded under a superseded key
```

**That number is true and reads as a catastrophe, and it is almost entirely
redundant.** `predict` re-logs every still-live fixture on every tick, so once
an alias lands the loop starts writing the same outcomes under the new key and
the old rows become duplicates of observations the ledger already holds:

| | |
|---|---|
| distinct outcomes observed under a **current** key | 326 |
| stale-key outcomes that **already have a live twin** | **223** |
| outcomes the ledger holds **nowhere else** | **6** |

So what is actually at risk is **six observations against a 200 bar**, all of
them la_liga, and the quarantine decision is safe rather than costly. Both
numbers are now printed, because printing only the 284 makes a six-observation
loss look like a disaster and printing only the 6 hides what is being deleted.
Unmeasured stays distinct from zero, as `Criterion.met` and `Breaker.tripped`
already are.

**And this is why `settle` is deliberately NOT taught to resolve keys.** It
would recover those six and make every one of the 223 settle twice - one
fixture counted as several observations, which is the row-versus-observation
defect fixed the day before, returning through a second identity instead of a
second tick. Six observations is not worth changing how the entire historical
ledger is graded. Recorded as a decision, not as an omission.

### Section 16 explained every negative-coefficient feature backwards

**Found by reading `predict --explain` output for coherence rather than for
plausibility**, which is the only way this one shows up - each sentence reads
perfectly well on its own. A Barcelona home fixture priced at **1.28**:

```
Model puts Home at 82.1%, mainly because of the cross-book consensus leaning
to the home side, the cross-book consensus leaning to the away side and the
cross-book consensus leaning to a draw.
```

Three probabilities that sum to one cannot all be rising, and the market was
emphatically not leaning to a draw. The same fixture's Draw sentence cited **"a
weak home-side rating"** for Barcelona.

**One sign was answering two questions.** `Contribution.direction` is
`sign(coef * value)` and it decided both

- which clause the feature goes in - "mainly because of" against "despite",
  which really is a question about the push, and
- which of the template's two phrases is used - and the templates describe the
  **feature**, not its effect. "A strong home-side rating" is a claim about the
  rating.

So every column with a negative coefficient was described backwards. A *low*
`consensus_prob_draw` pushing Home up rendered as "the consensus leaning to a
draw", and a *high* `elo_home` pushing Draw down rendered as "a weak home-side
rating".

`value_direction` is the sign of the standardized feature and now picks the
phrase; `direction` keeps the push and keeps the because/despite split. Same
fixture after:

```
Model puts Home at 82.1%, mainly because of the cross-book consensus leaning
to the home side, the cross-book consensus leaning away from the away side and
the cross-book consensus leaning away from a draw.
```

**Two things worth keeping.** The module's own docstring already drew this
distinction for a different reason - "a *low* rest-days figure is a
fixture-congestion story, not a negative amount of rest" - and the code then
picked between the pair with the wrong sign. And the test that pinned the
flip built its fixture with `value` hardcoded to 1.0 for both directions, so
it could only ever have tested the coupling it was meant to guard.

**This is also what a Section 16 defect looks like from outside: nothing.**
Every sentence was grammatical, confident and specific. The only tell was
arithmetic - three consensus features cannot all rise at once - and it took
putting the sentence next to the price.

### Thirteen clubs were named by their slug, so their history was invisible

**Found within a minute of making the note kinds visible**, which is the point
of the change that preceded it. The tick line used to read `40 note(s)`; it now
reads:

```
predict  36 outcomes logged; 25 note(s): 19x no live h2h price within the age
bound, skipped, 5x a team has no form history ...
```

Five of twelve efl_champ fixtures with no form history, and the clubs were
**West Brom, QPR, Sheffield United, West Ham and Lincoln** - none of them new.

**2026-08-26's alias generation wrote the archive SLUG as the canonical name.**
`Qpr`, `Westbrom`, `Sheffieldunited`, `Athmadrid`, `Parissg`. The rule was
already written down two sections above it - *canonical is always the spelling
the archive uses* - and the generator broke it.

**Nothing about identity broke, which is exactly why nothing reported it.**
`event_key` is built from slugs and `_slug("Westbrom") == _slug("West Brom")`,
so every key-level check passed, `reconcile` reported nothing, and settlement
kept working. The **feature store** keys team state on the raw archive name, so
`state[canonical_team(name)]` returned an empty history: zero matches played,
default Elo, imputed form. That is the same train/serve skew as yesterday's
`upcoming_features` fix, reintroduced through the alias **values** rather than
through their absence.

| club | matches invisible | club | matches invisible |
|---|---|---|---|
| QPR | 828 | Ath Bilbao | 798 |
| Ath Madrid | 798 | Paris SG | 775 |
| Ein Frankfurt | 680 | M'gladbach | 680 |
| Sheffield United | 506 | West Brom | 460 |
| La Coruna | 418 | Bristol Rvs | 368 |
| Le Mans | 190 | Sheffield Weds | 184 |
| West Ham | 46 | | |

**13 clubs, five leagues, 6,731 team-matches.** It was also **forking the
archive going forward**, which is what made it findable at all: `cycle`
backfills the current season through the same alias map, so `match_results` had
started holding one club under two names and the training walk was treating
them as two clubs.

Each canonical name is corrected to the archive's spelling with the slug form
kept as an alias, so the handful of rows already written under it still
resolve. **Verified key-neutral**: 312 stored events, 161 superseded before and
161 after, and zero rebuild targets moved. **Verified effective**: efl_champ
went from five fixtures reporting no form history to one, and that one is
Lincoln, whose Championship record really is two matches.

`reconcile` now reports the class, and `forked_names` is pure - the question is
about two dictionaries and testing it should not need a database.

**Swept across all nine leagues afterwards: 4 fixtures still report no form
history**, and each is genuine - Coventry (promoted to the epl), Elversberg
(promoted to the bundesliga), Lincoln (two Championship matches ever), and one
in efl_league_one. Nothing left in that note is an alias problem.

**One cost that cannot be undone, and it is small.** Today's predictions on
fixtures involving those 13 clubs were logged with the empty state, and Phase A
grades the **earliest** observation per outcome, so re-predicting would not
replace them. Roughly a tenth of today's sample. The blend result bounds the
damage: the non-price half of the feature set is worth about zero on top of a
price, so these are predictions with a correct consensus and a defaulted Elo -
worse, but not by much, and worth knowing rather than quietly repaired.

### Five defects found by reading the dashboard and the watchdog (2026-08-27, later)

All five came from running `service status`, `dashboard`, and one
`predict --explain`, and reading them. No provider quota was spent: `predict`
reads stored quotes and the loop was inside its cadence throughout.

**1. The two clocks collapsed into one when the cadence reached 28 hours.**
Phase 6 built the watchdog on two clocks — "is the process alive" and "is work
getting done" — and named keeping them apart as the whole design. `serve` slept
the entire remaining interval in a **single call**, so between ticks it wrote
nothing at all. That left the liveness bound no choice but to be three TICKS:
one `stale_after` graded both clocks, and at 28 hours it reads

```
  stale after      84.0 h
```

**A loop killed the moment after a tick reads RUNNING for the next three and a
half days** — so the 23-hour silence of 2026-08-25 would still be invisible
today, on the watchdog that exists because of it. The failure mode this file
names more than any other, silence that looks like health, had an 84-hour
window in the one component whose job is to report it.

The loop now wakes at least hourly (`HEARTBEAT_SECONDS`) and writes its
`skipped` heartbeat when it is not due, and each clock is graded against its
own bound — silence against how often the loop SPEAKS, staleness against how
often its work is due to LAND:

```
  silent after     3.0 h  (nothing said at all -> DEAD)
  stale after      84.0 h  (speaking, nothing landing -> FAILING)
```

It costs no quota: nothing is fetched on a heartbeat wake, and
`_seconds_until_due` counts only `success` rows, so a heartbeat cannot postpone
the work it exists to prove is coming.

**Two `serve` processes were also running**, which is what made the log reprint
its startup banner (14 banners in three days). Not a quota defect — the cadence
gate serialises them, because whichever wakes second reads a fresh `success`
and skips — but redundant. Both were stopped and one restarted through
`run-service.cmd`, which logged `skipped  no tick: within cadence, next due in
23.9 h` and spent nothing.

**2. The calibration curve was still counting rows.** `CALIBRATION /
RELIABILITY` summed to **n=22** while `RAW HIT RATE`, on the same screen,
reported **8 bets**. 22 is the settled ROWS and 8 the distinct observations.
This is the 2026-08-26 row-versus-observation defect in its third location,
and the one this file called "the worse half" when it named it: `predict`
re-logs an outcome whenever its price moves, so a curve built from rows is
weighted by how volatile each fixture was rather than by how often the model
was right — and Phase A's exit is graded on calibration.

It moved the curve materially, not cosmetically:

| band | observed, from rows | observed, from observations |
|---|---|---|
| 20%-30% | 9.1% | **25.0%** |
| 50%-60% | 88.9% | **66.7%** |

The fix landed in `status` and in `_standing` on 2026-08-26 and stopped one
panel short. Also: **the market is now part of an outcome's identity** in
`first_observation_per_outcome`, and `settled_predictions` returns it. Every
caller so far passes one market's rows, so the omission was invisible — but
the calibration panel pools every market, and a fixture carrying the same
outcome name in two markets would have had one of the two predictions dropped.
That collapse looks exactly like correct deduplication, so it gets a test.

**3. A calibration error from two observations was reported as a failed
criterion.** The phase panel said, for `epl/totals`:

```
held in Phase A: 3.0/14 days elapsed; 2/200 resolved predictions;
calibration error 0.429 > 0.05
```

An expected calibration error is a weighted average of per-bin observed
FREQUENCIES; from two observations every occupied bin holds one point and the
frequency is 0 or 1, so the statistic measures rounding. Presenting it as unmet
is the None-as-False mistake this file names three times elsewhere
(`Criterion.met`, `Breaker.tripped`, `BackfillOutcome`) — it sends a reader
hunting for a problem in the model that is really in the sample size.

**And `assess_phase_a`'s own docstring claimed the guard existed**:
"`calibration_error is None` means the check could not be run — too few
resolved predictions to bucket." `calibration_error` returns None only at
*zero*. So this is 2026-08-26's rule — *a guard that is described but not
invoked is indistinguishable from a guard that found nothing* — inside one
function's docstring and its own callee.

No new threshold was invented. Calibration is graded on the sample Phase A
exits with, so below `min_resolved` it is not yet gradable and the volume line
already says why; `0/200 resolved predictions; calibration not yet measurable`
also loses its redundant second clause. No decision changes: volume held every
one of these markets anyway, and calibration is still required the moment it
can be measured, including the None-at-full-volume case.

**4. Two different quantities were both called "edge", both with a `%`.** Same
pick, two commands a human runs side by side:

```
dashboard   mainz:paderborn Under  2.32  +18.8%
predict     Mainz v Paderborn      2.32  +43.1%
```

Neither is wrong. `confidence` compares the model to the de-vigged consensus,
so its edge is a difference between two probabilities — **18.8 probability
POINTS**. `predict.Pick.edge` is `p x price - 1`, the **expected return** per
unit staked. The panel showing +18.8% is the one a human reads before sizing a
bet, and 18.8% in that position reads as a return. The floor was worse: `edge
+1.4% is below the 2% floor` compares two percentage-POINT figures while
formatting both as percentages.

`STRONG_EDGE`/`MODERATE_EDGE`/`THIN_EDGE` have carried the comment "in
probability points" since they were written, and every render site dropped it.
The fact was written down and the output was wrong — by now the most common
shape in this file. Arithmetic unchanged; the unit is now stated by one `_pp`
helper so it cannot be kept at one site and lost at another. **No test pinned
the format, which is why it could drift at all**, and one does now.

**5. Section 16 named two views of one rating in opposite clauses of one
sentence.** A Mainz v Paderborn totals prediction explained itself as:

```
mainly because of a clear Elo rating advantage to the home side, despite a
well-rested away side and ratings that favour the home side outright.
```

`elo_expectation_home` is a fixed monotone transform of `elo_diff` — the same
information twice. Measured rather than assumed:

| measurement | value |
|---|---|
| corr(`elo_diff`, `elo_expectation_home`), bundesliga training | **0.9934** (n = 6,288) |
| fitted coefficients | **-0.0981** and **+0.1135** |
| share of gross push, this fixture | 8.6% + 10.0% = **18.6%** |
| how much of that push cancels | **92.3%** (net -0.0216 of 0.2820 gross) |
| the reason that actually drove it | `rest_days_away`, **47.4%** |

So the pair ranked second and third, was named on both sides of one sentence,
and between them moved the logit by almost nothing. Same family as the sign
flip found on 2026-08-26: grammatical, confident, incoherent, and visible only
by putting the sentence next to the arithmetic.

The wording now distinguishes the rating GAP from the win chance those ratings
IMPLY. **That does not fix the collinearity and is not meant to** — dropping a
feature is a model change and Section 10's gate owns those, and this file
already records what eyeballing a variant and keeping it costs. It stops a
sentence denying itself, and leaves what the model is doing visible rather than
disguised as two opposing football facts. The measurement sits next to the
template so it is not re-derived.

**The day's rule, and it is a sharper version of one already here.** Four of
these five were a fact this codebase had already written down — "the two
clocks", "in probability points", "too few resolved predictions to bucket",
"the worse half" — and an output that did not honour it. The existing rule says
a guard described but not invoked is indistinguishable from one that found
nothing. The sharper version: **a comment is not a guard, and this codebase's
comments are good enough to be mistaken for one.** Every one of these was found
by reading output against the comment that claimed to govern it.

### Six years out of the division was being read as six years of rest

**The largest claimed edge on the entire live board came from a feature that
was not measuring what it is named after.** Chasing the collinearity finding
directly above — where `rest_days_away` turned out to be the reason that
actually drove a sentence about Elo — meant reading the feature row itself:

```
rest_days_away  2254.0        every other club on the board: 105
```

Paderborn were last in the Bundesliga in 2020/21. **The previous fixture is
looked up within ONE division**, so for a promoted or returning club the last
recorded match can be years old, and the gap was reported as an observation of
rest.

**It costs twice, and the first cost is the one that reaches every fixture.**
Measured over 151,456 pooled rows in nine leagues:

| | |
|---|---|
| rows above a normal off-season | **501 (0.33%)**, median 818 days, max **6,315** (17.3 years) |
| pooled sd, with them | **94.84** |
| pooled sd, without them | **13.66** |

`StandardScaler` divides by that sd, so **every ordinary fixture's rest signal
was compressed to roughly a seventh of its true scale** by rows that are not
rest at all. And in the few rows they appear in they dominate: 2,254 days is 22
sd from the mean, 6,315 days is 66, and on that fixture the feature contributed
**47.4% of the whole gross push** — more than the cross-book consensus.

**INSUFFICIENT above the bound, not a cap.** Capping at a plausible off-season
would assert the club had a normal summer off, which is the guess-dressed-as-an-
observation that the no-prior-fixture case has always refused. None keeps
`_fit`'s missingness indicator, so "returning club" survives as a signal in its
own right and Section 16 labels it imputed — and `matches_played_*` already
carries "new to this division", which is what these rows really held.

**The bound is read off the data rather than rounded to look tidy.** The pooled
distribution runs 1,449 rows in [90,105), 330 in [105,120), 11 in [120,150),
then **0 in [240,300)** before absences resume at 160 rows in [400,500). 150
days sits above every off-season observed (~119 is the longest) and below the
band where absences begin.

**What it does to the aggregate: almost nothing, which is the point.**

| | before | after |
|---|---|---|
| epl h2h gap to market | +0.0135 | +0.0131 |
| epl h2h ROI | −3.06% | −2.28% |
| la_liga totals gap | +0.0190 | +0.0184 |

Both improve by 0.0004–0.0006 log loss, comfortably inside the noise — exactly
what the blend result predicts, since the non-price half of the feature set is
worth about zero on top of a price and 0.33% of the rows cannot move an average.

**The value is in the individual predictions, and there it is not small.** That
fixture's Under went **61.7% → 49.6%** — 12.1 probability points — and its edge
fell from the top of ~320 candidates to +6.7pp.

**And it explains why the promoted/relegated screen of 2026-08-25 found
nothing.** That screen segmented on `matches_played` and pooled log loss. This
defect lives in a different column and in single rows, so a pooled average is
precisely the instrument that cannot see it. **An aggregate that hides a
22-sigma input is not evidence of absence** — the screen's conclusion about
promoted teams stands, but it was never testing this.

### Three more from reading two reports, and 209 of them were 103 (2026-08-27, later still)

No provider quota was spent on any of this: `dashboard` and `reconcile` read
stored rows, and the loop stayed inside its cadence throughout.

**1. A panel titled "right now" was quoting day-old prices.**
`confidence.picks_from_open` argues in **three separate paragraphs** of its own
docstring that a candidate must not be shown "at prices no longer on offer" —
that is the entire reason it collapses per tick, and the entire reason it
collapses per superseded event key. It then quotes whatever survived, under a
heading that says *right now*, with nothing about when it was seen.

```
open rows 713, newest-per-outcome 561, kickoff ahead 555
age h: min 7.8  median 18.9  max 20.3
  [  6, 12) h   205
  [ 18, 24) h   319
```

**Two ticks, rendered identically.** 319 of 555 candidates were quoting a price
18 to 20 hours old. `seen_hours_ago` is carried out and rendered in both
display modes — the browsable list *and* the top-N, because the top-N is the
one whose claim is "right now".

**Deliberately not an age bound.** At a 28-hour cadence the freshest row that
can exist is most of a day old, so a bound tight enough to mean anything empties
the panel and one loose enough to keep it says nothing. An unmeasured age reads
`seen ?`, never as fresh.

**2. `edge +2.0pp is below the +2.0pp floor`.** Both sides render to one
decimal, so an edge of 0.0199 against a floor of 0.02 printed a comparison
stating its own contradiction. **The relation has to hold for the numbers as
DISPLAYED**, not only for the floats behind them — the probability-points fix
from earlier the same day, one level down. "does not clear" is true for every
edge that reaches the branch and costs no digit on any other line.

**3. `reconcile` reported 209 split fixtures across nine leagues. There are
103, and 2 of them are live.** Three errors, all in the direction that hides the
actionable case.

| | reported | true |
|---|---|---|
| split fixtures, nine leagues | **209** | **103** |
| bundesliga | 43 | 16 |
| book prices lost per tick, bundesliga | 384 | **2** |
| of the 103, still splitting on the last tick | — | **2** (both Elversberg) |
| residue an alias already merged | — | **101** |

- **Pairs were counted as fixtures.** Detection pairs every key in a kickoff
  group with every other, so a fixture under five keys emits ten rows — and the
  report counted rows and summed their costs. Pairs are how a split is
  *detected*, never how it is counted.
- **The cost was `min(books)`**, right for a pair and wrong from the third key
  on: with 15/14/1, `predict` reads the best-served key and the other **fifteen**
  books are what it never sees.
- **Whether the split was still HAPPENING was never asked.** The module has had
  `_in_latest_tick` since it was written and `find_superseded` has used it
  throughout. The split check — the one reporting the larger number — did not
  call it.

**A report that shouts 209 when 2 are actionable buries the two.** The panel
leads with the live ones now and names residue as residue.

**And a fourth, found by reading the fix's own output:** the per-tick cost mixed
eras *inside* one component. A merged fixture still holds the keys the alias
retired, whose books were lost once and long ago; counting them in a rate turned
two Elversberg fixtures genuinely losing **2** book prices a tick into a reported
**23**. `lost_books` is the total, `lost_books_now` is the rate, and they are
different questions.

**Same report, one heading covering two different facts.** `UnresolvedTeam.
confident` is False both for a suffix match and for *no match at all*, so
bundesliga printed *"2 match only at the END of the name, and A PERSON MUST READ
THEM. 'AC Milan' over 'milan' is right"* above two rows reading `archive slug
None` — a human asked to adjudicate a merge nobody proposed, and the count of
real judgment calls inflated by rows that are not judgment calls. Three groups
now, and the third uses `UnresolvedTeam.line`, which already said exactly the
right thing and was bypassed by a local f-string.

**The residue shape is now three for three.** The fixture-to-prediction
conversion divided by dead keys; the recommendation panel ranked dead keys; the
split report counted dead keys. Every time, a denominator that includes rows no
provider has written to since the aliases landed, in a different reader.
`reconcile` names them, and the quarantine decision is still the user's.

### Four more from a sweep for uninvoked callables, and one from the gate's own stderr

The recurring rule — *a guard described but not invoked is indistinguishable
from a guard that found nothing* — was run as a **sweep** rather than as a
maxim: every public callable in `src/` that nothing outside its own module
names. It had already found `explain` and `unresolved_team_names` by accident;
run deliberately it found four more, and one of them is the most consequential
version of the shape so far.

**1. Section 10 decided which model drives picks, and nothing read the
decision.** `db.current_champion` says, in its own first line, *"the version
currently driving picks"*. It has **no caller anywhere in the package** — not
one, tests included.

So the loop is complete except at the end. `champion retrain --apply` grades a
challenger with a paired bootstrap, promotes it, and writes `model_versions`
with its spec. `predict` then calls `_fit(x, y, seed=0)` on the whole archive —
which equals `CHAMPION_SPEC` by coincidence rather than by reference — and
would go on doing so after every promotion, forever.

**Nothing has been mispredicted**, because nothing has ever been promoted. The
failure was one `--apply` away, and it would have looked like a model change
that had happened: a new champion in the audit trail, a version string in the
review, and identical predictions. *A promotion nothing acts on cannot be told
from one that was never made.*

`champion.spec_for` is the missing caller. Three states, and the middle one is
the point: no promotion is `CHAMPION_SPEC` with version None ("never graded",
not "the default was chosen"); a promotion is its stored spec; and a champion
whose spec was never stored **raises**, because falling back to the default
would claim the promoted model *was* the default.

**2. The watchdog readout always exited 0, whatever it printed.**
`Status.is_healthy` exists, carries exactly the right tri-state (PAUSED counts
as healthy), and had no caller. `service status` printed DEAD and returned 0 —
so the one component whose entire job is to be checkable could be checked by
nothing but a human reading it. No supervisor, no scheduled task, no `||`.

**Two existing assertions had to change, and they are the evidence**: they
pinned `main(["status"]) == 0` on the FAILING case *and* on the DEAD case, and
passed throughout, certifying the exit code that hid the fault.

**3. A dead duplicate of the multiple-comparisons family size, whose test
pinned 18.** `paper.searched_family_size(leagues, markets)` and
`gate.family_size_for(registry)` are the same arithmetic and only one is
called. The dead one's test asserts `== 18`, which was the family size until
Asian handicap joined `MARKETS` and made it **27**. The live count moved, the
dead one's test stayed green, and a reader grepping for the family size finds a
passing test certifying a number the system no longer uses. Deleted.

**4. And one found by reading the gate's stderr rather than its stdout: a third
of every totals CLV number comes from a model that never saw a price.**
`gate epl` emitted the raw sklearn warning that CLAUDE.md records `backtest`
being taught to report itself:

```
UserWarning: Skipping features without any observed values: [0 1]
```

Indices 0 and 1 are `consensus_prob_over/under`. The archive's **results** start
in 2005 and its **prices** do not — h2h in 2012, totals in 2019 — so an early
walk-forward fold trains on rows where the price column has no observed value
anywhere. sklearn's imputer DROPS it, and the fold predicts off what is left
while appearing to use a price.

| market | blind folds | scored outcomes from a blind model |
|---|---|---|
| h2h | **0 of 4**, every league | 0% |
| totals | **3 of 4**, every league | **25–35%** |

**Every totals CLV interval in this file is between a quarter and a third
produced by a price-blind model**, and the gate printed "CLV measured on
archive, 4906 outcomes over 7990 matches, walk-forward" with no qualification.
`backtest` says it; `clv` — Section 19's *primary* criterion — did not.

Reported rather than dropped, the same choice `backtest` made: an absent column
is not a weak one. The note appears at every return path in `clv render`,
including the not-measurable one, and the gate's provenance string — which its
own docstring calls "not decoration" — now names the columns and the count.

**The test fixture is the instructive part.** `_feature_names` takes the
model's columns from `rows[0].features`, so a price key *omitted* before the
price era is not a blind column — it is no column at all. `build_features`
writes the key with None, and the fixture had to as well; otherwise the test
would have passed by never creating the condition it was written to catch.

**And two things confirmed rather than broken, both worth recording because
they were suspected:**

- **The current-season backfill is faithful.** `la_liga` shows 0 settled while
  `epl` shows 6, which looks like the settlement defect returning. It is not:
  probed against football-data directly, SP1/E0/I1 for 2627 return 16/10/10
  rows with the latest at **24/08/2026**, and the archive holds exactly those.
  D1 still returns HTTP 300. The publisher is where the data stops.
- **So the settlement lag is the publisher's, and it is days.** Fixtures played
  on 2026-08-25 and 2026-08-26 were unpublished on 2026-08-27. CLAUDE.md's
  Phase A projection lists settlement lag as an unmeasured caveat pushing
  right; it is now bounded below at **2–3 days**, and the pattern (published
  through Sunday, midweek fixtures missing) suggests batch updates rather than
  a fixed delay. Phase A exits on *resolved* predictions, so this is a constant
  offset on every row of that table.

### 173 numbers had changed since the last tick, and the model moved 20x more than the market

**Section 16's last uninvoked piece.** `explain.describe_shift` — "why this
number is not the number shown last time" — was written, tested, and called by
nothing. The reason it had no natural caller is the interesting half: the only
place holding both numbers is `picks_from_open`, whose entire job is to throw
the older one away. The per-tick dedupe is correct for ranking and destroys the
evidence that anything moved.

Keeping the runner-up costs one dict, and the live board immediately produced
**173 moves across nine leagues**:

```
Under moved up from 48.3% to 61.6%; no validated news update is attached to
this change, so the cause is the price and feature refresh rather than team news.
```

**Then the obvious question — is a 13-point move between two ticks normal? —
turned out to be worth asking.** Measured over every consecutive pair of
observations of one outcome in the live ledger:

| | median | p90 | max |
|---|---|---|---|
| model \|Δp\| | 0.0017 | **0.0220** | **0.3714** |
| market \|Δp\| | 0.0007 | 0.0043 | 0.0642 |

**7.2% of pairs move the model by 5+ probability points, and on those the
market's median move is 0.23 of a point.** Five times the market's spread at
p90 and a maximum of 37 points against 6.

**And every one of the largest is this week's own repairs, visible from the
outside for the first time:**

```
epl:2026-08-29:coventrycity:hullcity Draw
  model 0.639 -> 0.267   market 0.267 -> 0.270
  version logreg-h2h-n7809-through20260524 -> ...-n7818-through20260824
```

Coventry are promoted. The model called the draw at 63.9% while its features
were imputed, and landed on the market's own number to three decimals the
moment the current-season backfill gave the club a history. So the measurement
is dominated by the fixes rather than by intrinsic instability — **which is
itself the finding**, because of what Phase A does with it.

**Phase A grades the EARLIEST observation, so the repairs do not reach the
sample that decides promotion.** That decision is right — the earliest is the
prediction the system would have acted on — and it means the ledger Phase A
exits on is systematically pre-repair, on a week in which eight model-affecting
defects were fixed. Nothing could see the size of that.

`status` now prints the same calibration statistic on the LAST observation of
each outcome whenever the two differ. Not a second opinion on one number: **the
gap is the measurement**, and it separates "this model cannot calibrate" from
"this model moved a lot while the ledger was being filled" — only the second of
which is fixed by waiting.

**The first live run made the honest point immediately:** epl/h2h reads
**0.0351 first and 0.1037 re-observed** — the later number is *worse*. At six
settled outcomes both are noise, which is precisely why they are printed side
by side rather than one being chosen. The gap measures movement, never
improvement; the docstring says so because the first run said so.

**One more schema hazard, found while writing a test rather than by reading
output.** `_feature_names` built the model's input columns from
`sorted(rows[0].features)` — correct only because `build_features` happens to
emit the same key set for every row (38 for h2h, 31 for totals, union equal to
row zero on all nine leagues), and asserted nowhere. A feature added for some
rows and not others would have vanished from the model if the first row lacked
it: not imputed, not reported by the blind-column reporting `predict` and `clv`
now carry, simply never a column. **Silently absent is the one outcome with no
reader.** It is the union now — identical output today, different the first
time the invariant breaks.

The CLV test found it the hard way: a fixture that OMITTED the price key before
the price era produced no blind column at all, so the test would have passed by
never creating the condition it was written to catch.

### Four reports that were each right about a question nobody asked (2026-08-28)

All four found by running a reader and comparing its output to a fact the
codebase already held. No provider quota was spent: every command reads stored
rows, and the loop stayed inside its cadence throughout.

**1. The model's Brier was printed with nothing beside it.** `market_brier` was
computed per fold from the module's first version and never aggregated or
rendered, so the summary showed one half of a comparison. A Brier score alone
is uninterpretable in exactly the way this module's own rule 2 warns about for
raw accuracy — it is a proper score only against a baseline. epl h2h reads
market **0.5655** against the model's 0.6477, a +0.0822 gap in the same
direction as the +0.1576 on log loss. The test pins the **pairing**, not the
float: a number drifting back to being shown alone is the defect.

**2. The startup banner reported 1% of a cap that binds nothing.** It read
`27 requests per tick and 1/hour against a budget of 100`. That hourly bar
constrains nothing here. The number that sets the 28-hour cadence is
the-odds-api's calendar month, where nine leagues at two credits sit at **463 of
500 — 93%**, and it was invisible.

Phase 10 taught the GUARD about the monthly window after a four-hourly plan
would have burned the month in three days. It left the OUTPUT speaking only
about the hour, so a human reading the banner sees 1% and concludes there is
room for a tenth league — and the guard then refuses the loop at startup, which
is the right outcome reached by surprise. `provider_usage` is now one arithmetic
with two readers, the refusal filtering what the banner prints, so a utilisation
the banner computed its own way cannot drift from the one the guard refuses on.

```
  quota: the_odds_api 463 of 500 per month (93%)
  quota: cloudbet no cap measured - not a measurement of none
```

**3. A pooled table labelled itself with a league name, twice.** The bucket
panel is a roll-up and the render it borrows takes a league and a market, so
the dashboard passed the pair `"all reported"` twice — a heading that stutters
and that a reader can take for a league of that name. The first replacement was
a better literal, and it was **already wrong**, because `dashboard epl` runs the
same render over one league. It is a count now, taken from the rows the report
was built from: `pooled across 1 league(s) and 2 market(s)` against
`9 league(s) and 2 market(s)`. Same shape as every restated fact here —
correct the day it was typed, wrong the first time the caller differed.

**4. `reconcile` listed 128 aliases to add, and all 128 were already added.**
The largest of the four. Every league's report ended with *"Add these under this
league's `team_aliases`"* and a block of registry lines — 16 for la_liga, 19 for
serie_a, 128 across the nine. Every single one was in `config/registry.yaml`
already.

Stored events keep the spelling they were written with, so a split an alias
merged two days ago is still two rows in `events` and still produces the pair.
**`unresolved_team_names`, three hundred lines down in the same file, already
knew this and says so in a comment** — *"a name that has SINCE been aliased is
still in the table and would be reported as needing the alias it already has"* —
and resolves through the registry before reporting. Its sibling never did.

Two details the first attempt got wrong, both caught by reading the output
rather than by reasoning:

- **The comparison has to be on SLUGS.** Event identity is the slug, so the
  registry's `La Coruna` and the stored `Lacoruna` are one key and two strings.
  Comparing names left **8 of the 128** looking outstanding when none were —
  and `unresolved_team_names` compares slugs here too.
- **Applied pairs are marked, not dropped.** Two questions are asked of this
  list, and they want different answers: *what should I add* wants the new
  ones, *which splits could no canonical be derived for* wants all of them.
  Filtering would have pushed every already-merged split into the panel that
  asks a human to adjudicate a merge.

**And that panel was over-reporting on its own account.** It fires when neither
spelling is in the archive — true of `Atletico Madrid` against its accented
twin, where the registry already maps **both** onto `Ath Madrid`, which the
archive does carry. la_liga was presenting two settled merges as outstanding
human decisions:

| league | splits "needing a human" | after |
|---|---|---|
| la_liga | 2 | **0** |
| bundesliga | 2 | 2 — Elversberg, the one real decision |

Same shape as the 209-splits-that-were-103 fix: *a report whose every line is
familiar is a report nobody reads, and the actionable line is what gets lost in
it.* Three occurrences now, all in `reconcile`, all a denominator or a list
padded with rows the registry had already dealt with.

**The day's rule is the previous day's, one notch further:** a guard described
but not invoked is indistinguishable from one that found nothing; a comment is
not a guard; and now — **a lesson learned in one function does not travel to
its sibling in the same file.** All four of these were facts this codebase had
written down, in a docstring or a comment, within a few hundred lines of the
code that did not honour them.

**Two things checked and found correct**, recorded because they looked like
defects and were not:

- **Every shift note in the recommendations panel said "moved up".** Across
  fifteen consecutive entries on different fixtures and markets, which is
  arithmetically impossible for h2h — Home and Draw cannot both rise alone.
  Counted across the whole report it is **91 up, 82 down**: the panel is
  edge-sorted, a rising model probability raises the edge, so the head of the
  list is selected for it. Not a sign bug.
- **The Bundesliga 2026/27 archive is still unpublished** (HTTP 300, 18 lines
  of HTML), probed directly against football-data while E0 and SP1 return 200
  with real CSV. So the Elversberg alias stays blocked for the recorded reason,
  and the "only HTTP 200 with a real header" guard is doing its job on exactly
  the payload that used to parse as an empty season.

### Section 10's retirement could never fire (2026-08-28)

**The fifth finding of the day, and the one with teeth.** `champion review`
showed two quarantined challengers, both reading `attempts 1 of 3`. They are
two different proposals, so that is correct — but chasing why the counter
never seemed to move found that it *cannot*.

`db.count_quarantines` matched on the challenger's exact version string, and
`version_of` embeds the training archive's row count and end date:

```
logreg-totals-roll2800-n7827-through20260524
```

**`cycle` backfills the current season on every tick, so both move.** The same
proposal retrained tomorrow is a different string, the count resets to zero,
`attempt` is permanently 1 and `retired` permanently False. Section 10 retires
a challenger after three consecutive failures and writes the decision down
"because a silent drop and a considered rejection are indistinguishable
afterwards" — and three failures would have had to land *between two archive
refreshes*. A nightly retrain would have retried a dead idea forever, each run
looking like its first.

**Proved rather than reasoned about:** both stored entries say
`through20260524`; `match_results` for la_liga now reaches **2026-08-24**.

**`review_suspects` had the same key, and its own docstring already said what
that key prevented** — *"a challenger that failed three times is one thing to
look at, not three."* So three failures of one idea rendered as three ideas
that had each failed once, in the report where a human decides whether to keep
pursuing it. Third time in one day that a lesson written in a docstring was not
applied by the code beneath it.

Both now key on what **changed** (`window: None -> 2800`), which is stable
across archive growth and was already computed and already stored. `attempts`
takes the larger of the rows in the group and the largest stored `attempt`:
both can only under-count, for different reasons — the column holds what the
code believed at the time and every historical row was written as 1 by this
defect, the row count is what the append-only log actually holds.

**Two guards audited and found correctly deferred**, recorded so the next
sweep does not re-open them:

- **`risk.may_bet` has no caller in the betting path.** `risk` is imported by
  `dashboard` alone, and `may_bet` is read in exactly one place in `src/` —
  `risk.render`, to print a label. That looks like the `current_champion`
  defect exactly. It is not: `armed` is a hardcoded `False` with no schema
  column, no CLI and no registry field, because Section 20's arm step is
  delivery item 12 and is not built. The guard has nothing to gate yet, the
  same judgement CLAUDE.md already reached for `validation.scrape_failure`.
  **It becomes a defect the moment arming exists**, and that is the one thing
  item 12 must not forget.
- **Phase B's staking path is unit-covered** even though it has never run:
  sizing only on positive edge, flat-before-Kelly while `settled_bets` is low,
  and the per-event correlated cap. Worth knowing before October, since Phase A
  is projected to exit into it with no production rehearsal.

**Residue re-measured 2026-08-28 (twice, the second time with the per-league
tick fix in place), and it is unchanged and entirely inert:**

| | |
|---|---|
| superseded keys, nine leagues | **161** |
| of those, written to in the most recent tick | **0** |
| stranded prediction rows | **284** of 735 (39%) |
| observations the ledger holds nowhere else | **6** (all la_liga) |

Identical to the 2026-08-27 figures, which is the point: nothing has been
written to a superseded key since the aliases landed, so the quarantine
decision is not getting more expensive by being deferred.

### The two paths that have never run, and the audit trail that misattributed the rest

**Coverage was measured for the first time and the gaps named exactly where
this project's defects have always survived: `main()` bodies and paths that
have not fired yet.** Three of them are now covered, and covering them found
two defects and confirmed one path correct.

**1. `ingest` had no test file at all** — 23%, and the uncovered 77% was
`ingest()` itself, the function every tick runs. It is where the Section 4
outlier gate turned out never to have been invoked, and where a `%` in a SQL
comment once broke the whole step after fetching and before storing.

Writing the tests found the defect immediately: **`held back N record(s)`
counted issues, which is neither held back nor flagged.** Not every issue
rejects its record — the price-shift gate "flags and never filters" by design,
and an untranslatable fixture status leaves the event accepted because the
prices are fine and only whether the match is on is unknown. Both were reported
as refused, sending a reader to look for rows that are all present.

**2. `status.advance` — the function that turns on staking — had no test.** It
is the A → B transition, and Phase A stakes zero by construction while Phase B
is active paper betting, so it is where the first money-shaped decision in the
system's life gets made. Projected to fire around the start of October 2026,
and unattended until now. **All seven tests pass unchanged: the function was
right, nothing was guarding it.** What they pin: it records the assessment's
OWN reason rather than a restatement (the phase log is the only place anyone
can later ask what the bars were), it commits, it refuses to promote past B
because B → C is Section 19's gate on different evidence, and an unmeasurable
calibration holds the market rather than passing it.

**3. Every automatic backfill claimed a person had run it.**
`trigger_reason` was hardcoded to `"manual"` at all three `record_run` sites
inside `backfill`, and `cycle` calls it on every tick — it is the step that
made Phase A able to exit at all.

```
('manual',    'football_data_couk', 'success', 257)   <- almost all automatic
('scheduled', 'the_odds_api',       'success', 123)
('scheduled', 'cloudbet',           'success', 118)
```

**263 rows say `manual`, and they are the only manual rows in the log.**
Section 22 asks for an immutable audit trail, and one that misattributes the
work is worse than one saying it does not know: a reader asking what the loop
did unattended finds nothing and concludes it did nothing. The schema comment
has listed `scheduled` as a value since it was written.

**Coverage: 78% → 80%**, with `ingest` 23% → 75% and `settle` 42% → 69%. The
number is not the point — every one of these was a path that had never been
looked at, and two of the three were wrong.

**And the panels were re-checked against each other afterwards**, because this
file has already recorded one day when two of them disagreed about one metric
on one screen. `status`, the hit-rate panel, the bucket calibration table and
the reliability curve now all read the same 6 settled epl/h2h observations and
the same 33.3%.

### Section 12's void state was built, tested, and structurally unreachable

**The most consequential find of the day, and it was reached by reading
`settle.py` after noticing its coverage was 42%.** `VOID_STATUSES` matches a
fixture status of postponed, abandoned or cancelled. `Event` had **no status
field at all**, so no connector could carry one, so the `events` INSERT never
named the column and every row took the schema default:

```
events.status: [('scheduled', 312)]
```

A prediction on a postponed match therefore never settled and never voided. It
stayed `pending` forever — and **from Phase B its stake leaves the bankroll
when the bet is struck and never comes back**, so the bankroll is permanently
debited for a match that will never be played. Phase B starts in October.

**The field exists; nothing carried it.** Found by reading stored
`raw_payloads` rather than by spending a request: cloudbet ships
`events[].status`, and all 18 events in the newest competition document said
`TRADING`. the-odds-api and football-data ship no event status at all.

Wired the way this codebase already handles a provider vocabulary:

- the connector records `provider_status` **verbatim** (Section 3);
- `canonical.EVENT_STATUSES` translates only values **seen in a real payload** —
  the same standing rule as the market aliases, so `POSTPONED` returns None
  today because nobody has observed one yet;
- an untranslatable status is **reported by `validate_events` and never
  guessed**. A void returns the stake, so voiding on a guess pays money out on
  one; the fixture keeps `scheduled` and a human adds the mapping having
  actually seen the value;
- `EventStatus` is an enum **pinned by a test against the schema's own CHECK**,
  because two vocabularies agreeing by comment would fail at the INSERT on a
  postponement — the one moment the path finally matters.

The upsert never downgrades a status back to `scheduled`: several providers
write the same event per tick in an order nobody controls, and one still
calling a fixture tradeable must not undo another's postponement.

**Verified live, at zero metered quota** — cloudbet has no measured cap, so
`ingest epl --provider cloudbet` alone: 20 events touched, status written, no
untranslated-status issues, and the Section 4 outlier gate caught one real
price move on the same run.

**And the case cloudbet's status cannot catch: a fixture that vanishes from
the board entirely.** `settle`'s tally called that `pending`, the same word it
uses for "the publisher is two days behind" — one of which is fine and the
other is exactly what the void state exists for. `overdue` counts open
predictions more than **7 days** past kickoff with no result, against a
publication lag measured at 2–3 days. **Deliberately not a void threshold**:
this module's own docstring refuses to infer a void from an absence, and
counting the absence is not inferring from it. An unknown kickoff is never
counted — absent is not late.

`settle.run` had **no test at all** before this.

### Three render sites for one quantity, all saying per cent and meaning points

`confidence._pp` was introduced when two different quantities were both called
"edge" with a `%`, and CLAUDE.md recorded the fix as *"the unit is now stated
by one `_pp` helper so it cannot be kept at one site and lost at another."*
**It was one helper in one module, and the same quantity was rendered in two
others.**

| site | rendered | is |
|---|---|---|
| `buckets` gap column | `-4.42%` | −4.42 **points** |
| `dashboard` calibration panel | `-40.0%` | −40.0 **points** |
| `confidence`'s own bucket message | `+2.9%` | +2.9 **points** — in the module that owns the helper |

All three are a difference between two probabilities. `-4.42%` invites a reader
to take it for a relative error of four per cent, on the table Section 14 uses
to decide whether a price band behaves as the model claims. The helper moved to
`odds`, which everything can reach without closing a cycle, and a sweep
confirms the only remaining `%` on this shape are genuine ratios — ROI, and
`predict`'s expected return, which this file already distinguishes by name.

**And a fixture that was a different TYPE from the thing it stood in for.**
`cycle`'s settlement summary was `str(tally)` — a raw Python dict in the log a
human reads — and because `str()` accepts anything, the test stub was free to
return the *string* `"1 won, 1 lost"` where `settle.run` returns a tally dict.
The step's entire summary went untested. Same family as the
`[settled(...)] * 100` fixtures: **a fixture that is not shaped like production
cannot exercise production.**

### Section 14 said "model too optimistic" on every band of every league, and had to

**Found by running `buckets epl` and noticing the note column said the same
thing five times.** All five bands, on every league, every run — which is the
same tell as the "moved up" one earlier the same day, and this time it was a
defect.

**The calibration gap was measured on the outcomes the STRATEGY BACKED.** Both
sources are edge-selected: `bets_from_paper` keeps `stake > 0`, and
`bets_from_archive` kept `probability * price > 1.02`. Backing an outcome means
the model is above the market on it, so that sample is selected on the model's
positive noise and its gap is **negative by construction, for any model,
including a perfectly calibrated one.** The panel then routed every such band
to the Section 10 overfit review — sending a reader hunting for a model defect
that is really the selection rule.

**CLAUDE.md already records the mechanism, about this exact rule**, in the
blend section: *"the bets are a sample of the model's largest positive errors —
and the market being right in that sample is the finding."* Written down, not
honoured, in a different file. Third occurrence in one day.

Graded on **every priced outcome** instead — in the same walk-forward pass,
since the fits are the expensive part and they are shared. The sign flips on
three of five bands:

| bucket | backed only | every outcome | n |
|---|---|---|---|
| heavy favourite | −4.42% | **+2.89%** | 1,537 |
| moderate favourite | −3.66% | **+2.34%** | 2,066 |
| pick'em | −2.99% | +0.66% | 1,925 |
| moderate underdog | −7.46% | **−0.70%** | 9,550 |
| longshot | −6.64% | **−0.53%** | 7,236 |

The paper source keeps only staked rows and **a stake IS the selection**, so it
passes no calibration sample and the panel says the half cannot be graded
rather than grading it on the backed subset.

**And the flag itself had no error bar, in the one project that corrects
everything else.** It compared the gap to a flat 2% behind a 100-bet floor —
and at n=100 with p=0.5 the binomial standard error *is* 5%, so a 2% gap there
is 0.4 sigma and was being called a miscalibration. `backtest` Bonferroni-
corrects, `champion` runs a paired bootstrap, Section 19 demands an interval
excluding zero; Section 14 used a literal. The gap must now clear **2.576
standard errors**, a 95% bar corrected for the five bands a reader sees at once.

**What that does to the actual result, and it is the useful part:**

| league | heavy fav | mod fav | pick'em | mod dog | longshot |
|---|---|---|---|---|---|
| epl | **+2.89%** | +2.34% | +0.66% | −0.70% | −0.53% |
| la_liga | +0.70% | **−2.98%** | −2.08% | +0.32% | +0.90% |
| serie_a | +1.53% | **+3.01%** | +1.63% | −0.88% | −0.40% |

**15 bands flagged became 3, and those three disagree in sign** — epl's heavy
favourites read pessimistic, la_liga's moderate favourites optimistic, serie_a's
pessimistic. That is what a 5-band-corrected bar looks like over fifteen tests,
and it is the same trap this file already names: *"on EPL alone the 20-38 band
showed the model beating the market by 0.0113 — on n=59."*

**The real finding underneath, once the artefact is gone: the model is well
calibrated where the data is.** The two largest buckets — moderate underdog
(n≈10,000) and longshot (n≈6,500) — sit within **one percentage point** on all
three leagues. The disagreements are all in the favourite bands, which are five
times smaller and where the leagues do not agree with each other. That is
consistent with everything else here: the model carries the cross-book
consensus and adds ~nothing to it, so it inherits the market's calibration and
its own contribution is too small to bend it.

### The residue in a third denominator, and two rules finally made into tests

**56% of "upcoming fixtures" were keys nothing can write to.**
`load_upcoming_fixtures` returns every stored event, and 102 of the 179 inside
the 72h window are superseded keys no provider has touched since the aliases
landed. They can never be predicted on, can never settle, and sit in that list
indistinguishable from a fixture that failed to convert.

| league | fixture rows | real fixtures | dead keys |
|---|---|---|---|
| efl_champ | 31 | 12 | 19 |
| efl_league_two | 30 | 12 | 18 |
| la_liga | 23 | 7 | 16 |
| bundesliga | 21 | 9 | 12 |
| **all nine** | **179** | **77** | **102 (56%)** |

**That is the third reader this residue has cost**, after the conversion rate
that divided by it and the recommendation panel that ranked it. Here it is one
`no live price within the age bound, skipped` note per dead key per tick —
bundesliga printed 20 notes for 9 fixtures, and efl_champ's 19 were what buried
the single line saying `only 1 book(s) price the full market`, the line that
would have caught the alias regression a day earlier.

**Deduplication, never a filter.** A superseded key is dropped only when its
canonical twin is present in the same list; alone, it is the only copy of that
fixture there is, and dropping it would lose a fixture rather than a duplicate.
An unregistered league is kept too — that is a finding for `find_superseded` to
report, not a reason for `predict` to stop seeing the fixture. **Nothing is
deleted**: this changes what is iterated over, not what is stored, so the
user's decision to leave the residue costs nothing but disk. Verified live, and
the Elversberg pair correctly survives as two, because neither spelling has a
canonical and so neither key rebuilds to the other.

**And two of this file's own rules became tests, having been prose until now.**

- **`a market is live only when the registry, the translator, AND the fetcher
  all name it`** — stated after `totals` was registered on nine leagues,
  modelled, backtested on all of them and never once predicted. For every
  market that is both registered and modelled, `MARKET_ALIASES` must map to it
  and **the-odds-api must actually be asked for it** — that provider
  specifically, because `predict` needs three books and Cloudbet is one, so a
  market only Cloudbet is asked for can never clear the consensus minimum.
  **Verified by reintroducing the defect rather than by reasoning about it:**
  `DEFAULT_MARKETS = "h2h"` fails with *"totals is registered and modelled, but
  the-odds-api is asked only for ['h2h']"*.
- **The CLI entry points**, where coverage is 23–42% and where CLAUDE.md
  already recorded why `dashboard`'s missing `load_dotenv` survived: *"No test
  covers `main`."* Three static checks over every module defining one,
  discovered by parsing rather than from a list a new CLI can be left off — it
  loads `.env` by an explicit path, and its exit code reaches the shell.

Both tests assert **that the sweep found anything at all**, because a
comprehension matching nothing passes every parametrised test beneath it — the
`[settled(...)] * 100` failure mode, in its collection-time form.

**Coverage measured for the first time: 78%**, and the gaps are exactly the
`main()` bodies — `ingest` 23%, `predict` 39%, `backfill` 41%, `settle` 42%.
That is where this project's defects have historically survived, and it is now
partly guarded statically rather than left as a number to feel bad about.

### Five guarantees checked against the running database, and one claim corrected

**The audit trail's immutability was asserted and never checked.** A trigger
declared in `schema.sql` and absent from the database is an audit trail that
can be rewritten, and it fails in the safest-looking way possible: everything
keeps working. Verified — **nine declared, nine installed**, and propagating to
hypertable chunks, which is the subtlety that matters because a trigger on the
parent has to reach every chunk or a DELETE lands on a chunk directly and
succeeds.

**And one claim in this file was wrong.** It said `data_validation_log` "is
append-only by trigger". It is not, and **must not be**: `reviewed_at` is meant
to be set later, and the schema says so in a comment directly above the partial
index that reads it. Every sibling log has the trigger, so the absence reads as
an oversight unless something records that it is one — both halves are pinned
by a test now, because **an absence that is correct reads exactly like one that
is not.**

**Schema drift: none.** 15 tables, every column in `schema.sql` present in the
database and vice versa. This project has already reasoned about the hazard —
`market_probability` was added to `predictions` after the table existed, and
the note reads *"a column written inline in CREATE TABLE would apply only to
fresh databases, leaving schema.sql describing two schemas that differ in what
they refuse."* Nothing compared the two until now. A drifted schema is the
worst kind of quiet: everything works on the machine that has been running, and
a fresh deployment silently accepts a row this one refuses.

**The watchdog's `DEAD` state, verified against the real loop's rows** rather
than against a fixture — CLAUDE.md recorded it as needing "time travel" and
covered only by unit tests. Reading `health_from_db` with the clock moved
forward: `RUNNING` at now, **`DEAD` at +4h** (past the 3h silence bound), and
`is_healthy` False with it. **`FAILING` cannot be reached this way and that is
correct**: it means alive-and-ticking-but-nothing-landing, and moving the clock
forward makes the heartbeats stale too, so silence wins. It stays reachable in
production — a loop whose ticks keep failing writes heartbeats while its
successes age out — and stays unit-tested.

**The archive figures all verify**, and they grow: `match_results` 77,274 →
**77,404**, `historical_odds` **1,857,472**, totals opening 198,162 →
**198,942**, epl asian_handicap 28,944 → **29,010**. The daily current-season
backfill is why. Nothing here is wrong; a future reader should expect these to
drift upward rather than "correct" them.

**And one thing that looked like a regression and was not.** `predict epl
--dry-run` appeared to report a single note — "no fixture had a usable live
board" — with no per-fixture reason, minutes after a successful ingest. It was
reporting all nine, correctly: an em-dash written as a cp1252 byte made `grep`
treat the stream as binary and stop. The fixtures were declined because that
ingest was **cloudbet only**, so one book priced each, below the three-book
minimum. The system was right and the reading was wrong, which is worth
recording precisely because this file is otherwise a list of the reverse.

### One statistic, computed four ways, disagreeing about voids

**The most consequential of the day's later finds, and it is about money.**
`gate.ledger_from` excludes voids from ROI and says why: *"a returned stake is
not a resolved wager, and Section 12 keeps it as a distinct settlement state
precisely so it does not get averaged into one."* `status` and
`dashboard._standing` filtered on **stake alone**. A void returns the stake, so
it landed in the denominator and contributed nothing to the numerator.

Measured on ten bets returning +2 units alongside ten voids:

```
gate      bets= 10  staked= 10.0  ROI=+20.0%
dashboard bets= 20  staked= 20.0  ROI=+10.0%
```

**One market, one screen, a factor of two, and the gate is the side that
promotes.** `dashboard`'s own docstring names this outcome exactly — *"a
dashboard computing ROI its own way would eventually disagree with the gate
that promotes on it, and then the interesting question is which one is
lying"* — making it the **third** time that module has broken its own stated
rule, after `_standing`'s row count and the calibration binning below. First
one about money.

Invisible while Phase A stakes nothing. **It fires on the first void of Phase
B**, which starts in October. `paper.staked_wagers` is the one definition now,
with a test that greps the modules for a re-inlined filter so a fourth copy
fails rather than drifts.

### The reliability table did not have to add up to the number beside it

Section 18's calibration panel exists to **explain** the expected calibration
error `status` prints — and it carried its own copy of the binning, identical
line for line, down to the `(p > low or index == 0)` rule that closes the first
band at the bottom. Change either and the table stops reconciling with the
statistic next to it. `paper.calibration_bins` is the one binning; the ECE is
its count-weighted mean of |gap|, and the test asserts that fold **exactly**
rather than approximately. Output is byte-identical on the live board.

`backtest._calibration_error` is deliberately left alone — it works on a
flattened one-hot numpy array across every class of the archive walk-forward,
a different shape from a list of settled paper observations, and collapsing
them would be a worse coupling than the one removed.

### The multiple-comparisons correction was off by default, in both graders

`paper.family_size_for`'s own docstring names the flaw: *"`backtest
--family-size N` is a number a human has to remember, and the single run where
it is forgotten is the run that promotes noise."* The gate was taught to count
it from the search space. **The two commands that produce every published
interval in this file were not.**

| command | default | when uncorrected |
|---|---|---|
| `backtest` | **1** | printed a note asking for a re-run |
| `clv` | **1** | **printed nothing at all** |

`clv` is the worse one: CLV is Section 19's *primary* criterion, its renderer
added the "corrected for N searched" line only when N > 1, and **the three
leagues whose CLV intervals exclude zero are the finding that whole table hangs
on.** A bare `clv <league>` reported them uncorrected with nothing saying so.

Both default to the search space now — 27, the same number the gate uses — and
the flag still overrides for a deliberately narrower search:

```
ROI -0.17%  95% CI [-7.92%, +7.57%]
(Bonferroni-corrected for 27 searched combinations, z=3.113)
```

`family_size_for` moved to `paper`, beside `corrected_z` and `FAMILY_ALPHA` —
the rest of the same machinery — because `backtest` cannot import `gate`:
`clv` imports `backtest` and `gate` imports `clv`. `gate.family_size_for`
still resolves, so its callers and tests are untouched.

**The failure this exists for has already happened once:** on the first
nine-league run Ligue 1 came back [−9.29%, −0.02%], an interval excluding zero
on the losing side. Had it landed on the other tail it would have looked like
an edge.

### What quarantine would strand, and three spellings of one market key

**`quarantine` is the only function in this codebase that deletes rows, and it
had no test.** It removes `odds_quotes`, `event_provider_ids` and `events` —
and **not** `predictions`, which is right: a row saying what was believed and
at what price stays true whatever happens to the event under it, and Section 22
wants that record intact.

**The consequence is what nothing stated, and it is invisible afterwards.**
Once the event row is gone those 284 predictions join to nothing. `settle`
counts them pending forever, and the **overdue counter added the same day
cannot see them at all**, because it reads `commence_time` off the event row
and deliberately refuses to call an unknown kickoff a late one. Quarantining
would take rows that are permanently unsettleable and make them permanently
silent as well.

Two changes, no behaviour lost: the archive file now carries
`stranded_predictions` alongside what it deletes — recoverable is the property
that makes this operation safe to take, and it has to cover the rows it strands
as well as the rows it removes — and the report says so **at the decision**
rather than only in the log written after it.

Both readers were checked and are safe either way: `picks_from_open` drops a
NULL kickoff *before* it resolves a key, and `_current_key` guards missing team
names. **The standing decision to leave the residue is unaffected** — this only
makes the cost of reversing it visible before it is paid.

**And three independent spellings of one market key, agreeing by coincidence.**
Found by listing every module-level constant in `src/` and grouping by value:

| where | what |
|---|---|
| `features.MATCH_ODDS` | the model factory's key |
| `football_data.MARKET_1X2` | what the connector writes into `historical_odds.market_key` |
| `db.load_training_matches(market_key="h2h")` | a bare literal default |

They must match — the connector writes the archive and the model factory reads
it — and nothing made them. **Rename the market in one place and the archive
still holds the old string:** the backtest looks up a key no row carries, finds
nothing priced, and reports *"market not measurable — no priced rows in any
fold."* That reads as a data problem rather than as a rename, which is exactly
what makes it worth a test instead of a comment.

The same sweep had already produced `confidence.CALIBRATED_TOLERANCE` restating
`buckets.CALIBRATION_TOLERANCE` under a comment claiming they matched. The
remaining collisions it raised are unrelated concepts sharing a number — 0.05
is both `STRONG_EDGE` and `FAMILY_ALPHA` — and are left alone.

### The sweep that came back clean, and what 2026-08-28 leaves behind

**Every public property and dataclass field in `src/` was checked for one that
nothing reads**, because `market_brier` turned out to be exactly that at the
start of the day — computed per fold since the module's first version,
aggregated nowhere, rendered nowhere. **There is no second hole of that shape.**
The candidates the sweep raised are all wired: `value_direction` is read by the
template selector (its regression test asserts the behaviour rather than naming
the property, which is why the sweep missed it), `market_label` by the tick
renderer, `bankroll_resets` by the safeguard panel, `exit_code` by
`backfill.main`. Recorded as a negative result so it is not re-run on a hunch.

**All sixteen CLIs are now smoke-tested in-process** (`--help`, which exercises
module import and argparse construction). That is the class `dashboard`'s
missing `load_dotenv` belonged to one step further on — it raised before
rendering anything, and the one-line explanation of why it survived was "no
test covers `main`".

**And the panels were re-checked against each other after everything above**,
because this file already records a day when two of them disagreed about one
metric on one screen. `status`, the hit-rate panel, the pooled bucket
calibration table and the reliability curve all read the same **6** settled
epl/h2h observations and the same **33.3%**.

**Where the day leaves the project.** Fifteen defects fixed, every one found by
running a reader and comparing its output to a fact the codebase already held.
The three that would have cost real money, in order:

1. **Section 12's void state was unreachable** — from Phase B, a postponed
   fixture permanently debits the bankroll.
2. **Section 10's retirement could never fire** — a dead challenger would be
   retried forever, each run looking like its first.
3. **Section 14 called the model miscalibrated on every band of every league**,
   and routed all of it to the overfit review, on a statistic that could not
   have said anything else.

**The rule the day produced, in three escalating forms:** a guard described but
not invoked is indistinguishable from one that found nothing → a comment is not
a guard → **a fact written in one file is not enforced in another**, which
happened five separate times today (`blend`→`buckets`, `unresolved_team_names`→
`alias_suggestions`, `buckets`→`confidence`, `confidence._pp`→two other render
sites, and `review_suspects`'s own docstring→its own key).

**And a second, about tests:** *a fixture that is not shaped like production
cannot exercise production.* Three instances — `[settled(...)] * 100`, a
settlement stub returning a string where `settle.run` returns a dict, and a
`cycle` stub whose backfill signature hid an audit-trail defect.

### Four defects the readers hid from themselves (2026-08-28, later)

All four found by running a reader and comparing its output to a fact the
codebase already held. No provider quota was spent: every command reads stored
rows and the loop stayed inside its cadence throughout.

**1. A price that had not moved read as the stalest thing on the board.**
`confidence._seen` says it reports "how old the quoted price is" and read
`predicted_at` off the surviving prediction row. But `Pick.idempotency_key`
includes the price, so an **unchanged price writes no row at all** and its
stamp ages with every tick that confirms it. The number measured how long
since the price last MOVED - anti-correlated with the freshness the panel
claims, since a price standing untouched across three ticks is the one most
likely still on offer.

| fixture | panel said | board carried it |
|---|---|---|
| crystalpalace:manchestercity h2h | **37.5 h** | 25.4 h ago |
| tottenhamhotspur:newcastleunited h2h | **36.2 h** | 25.4 h ago |

The age is now taken per (fixture, market): the newest observation of ANY
outcome in it is when `predict` last read that market off the board. No second
query, and it can only UNDER-state freshness - a market where nothing moved
writes nothing and keeps its older stamp - which is the safe direction for a
staleness warning. Verified live: every fixture re-read at the last tick now
reads 25.5 h, and **the one genuinely stale fixture is the panel's own
top-ranked candidate**, previously indistinguishable from the rest.

**2. 27 printed strings the console could not encode as text.** On a cp1252
console Python writes U+2014 as the single byte 0x97, which is not valid
UTF-8; `file` calls the result "Non-ISO extended-ASCII text". CLAUDE.md
records what that cost - `predict --dry-run` appeared to report one note when
it was reporting nine, because grep saw the byte, called the stream binary and
stopped - and wrote it up as *"the system was right and the reading was
wrong"*. That lets the code off. **A reader whose output truncates under grep
hides its own findings**, and `predict` is the reader with the most notes to
hide.

The convention was already ASCII ` - ` almost everywhere; these 27 across 8
modules were drift with nothing enforcing it. Docstrings keep their 80
em-dashes - they are read from a UTF-8 file and never printed. A static sweep
now asserts no non-docstring literal in `src/` carries a character the console
cannot encode, and it reads f-strings, which is how most of these were
written - **verified by reintroducing one into `settle`'s header and watching
it fail**, not by reasoning about `ast.walk`.

**3. The zero-quota diagnostic could only run 6 hours in 28.** `predict
<league>` is the command this file reaches for after every regression - it
reads STORED quotes, costs nothing, and is what recovered 147 observations
after the alias defect. Run today it returned, on all nine leagues, for every
fixture:

```
no live h2h price within the age bound, skipped
```

Nothing was wrong. `DEFAULT_MAX_QUOTE_AGE_MINUTES` was a flat **6 hours**
against a **28-hour** cadence, so between ticks the freshest stored quote is
up to a full cadence old - measured 12.8 h to 25.6 h per league. The
diagnostic worked for ~21% of every cycle and printed **the same sentence as a
real outage** the rest of the time. The words that report the worst failure
this system has are the words it prints when nothing is wrong.

One number was answering two questions, and they need opposite bounds:

| question | measured against | value |
|---|---|---|
| is the board recent enough to BE a board? | now | 1.5 cadences |
| was this BOOK in the latest refresh? | the event's own newest row | 30 min |

Widening the first alone would have broken the second - letting a book that
stopped quoting a whole cadence ago sit on the board at a real price that was
true once, exactly what `latest_quote_rows` exists to prevent, arriving
through the fix for the other question. The second is measured against the
event rather than the clock, so it is **cadence-independent**: inside the loop
the newest quote is seconds old and it is the old 6-hour guard exactly; run by
hand a day later it is still that guard, which a bound against now cannot be.

30 minutes is measured, not guessed: **a whole nine-league two-provider tick
lands inside ONE minute** (2026-08-27 03:34, 42,376 quotes).

Verified live at zero quota against a 25.5-hour board: **la_liga 0 -> 24
picks**. And epl stayed declined, correctly - its newest refresh was a
cloudbet-only manual ingest, so the 20 the-odds-api books from 12 h earlier
are excluded and 1 book is below the minimum. **The inner guard doing its job
on the case that proves it.**

**4. And widening it removed a guard nobody had written down.** The same bound
decides what gets LOGGED. A prediction row asserts an outcome was available at
this price at `predicted_at`, and against the previous tick's board that is
not true - the price is a real one that WAS on offer, which is the most
convincing kind of wrong.

Reachable on the ordinary failure path: **`cycle` runs `predict` even when
`ingest` failed**, deliberately, so the board is then a full cadence old. The
6-hour bound blocked that *by accident*, as a side effect of being too tight
to run by hand. Phase A stakes zero so nothing financial turns on it today;
Phase B starts in October and sizes a stake from this price.

So: reading bound 1.5 cadences, **writing bound one**, and a pick past it is
counted and named rather than dropped silently. An age that could not be
measured holds the pick.

**The day's rule, which is the previous one inverted.** CLAUDE.md's standing
lesson is that a component is correct about a question slightly different from
the one being asked. Defects 3 and 4 are the other half: **one number
answering two questions is stable only while nothing forces them apart** -
here the cadence going 14h -> 28h - and the fix for either breaks the other
unless they are separated first. `Criterion.met`, `Breaker.tripped` and
`BackfillOutcome` are the same lesson about *states*; this is it about
*thresholds*.

**837 tests, lint clean.**

### Seven more, and the one that hid the only open issue (2026-08-28, third pass)

Same method: run a reader, compare its output to a fact the codebase already
held. No provider quota spent - every command reads stored rows.

**1. `reconcile` reported the single open issue as nothing.** `find_splits` and
`find_superseded` each filter their rows to one league and then measured the
newest quote across the **whole store**. The scope of the answer did not match
the scope of the question.

One `ingest epl --provider cloudbet` - the zero-quota check this project runs
constantly, cloudbet having no measured cap - moved the global mark **12.8
hours** forward, and every other league's current keys fell outside the
one-hour window at once. It fails in the direction that hides the actionable
case: a live split becomes "residue", under a report whose own words are that
residue *"cost nothing further"*.

```
bundesliga:2026-08-29:elversberg:leverkusen        20 books  03:34:44
bundesliga:2026-08-29:sv07elversberg:leverkusen     1 book   03:34:43
```

Written **1.5 seconds apart in the same tick**, and `reconcile bundesliga`
called all 16 of its splits residue. That pair is the single entry in "Known
issues - open". After the fix: **one league reports a live split, exactly the
two Elversberg fixtures, at exactly the 2 book prices per tick Known Issues
records**; the other eight report none. Third distinct fix to the
live-vs-residue distinction in this module, same lesson each time.

**2. Section 16's refusal was unreachable for the only non-linear model this
codebase builds.** `explain.contributions` documents raising rather than
approximating - and reads `pipeline.steps` one statement before the check that
uses it. `_fit(calibrate=True)` returns a `CalibratedClassifierCV`, which has
**no `.steps` at all**, so it raised `AttributeError`;
`predict._explanations` catches `(TypeError, ValueError)` by design, so an
absent explanation never stops a prediction being logged - and this went
straight past it and out of `predict.run`, **ending the tick**.

`calibrate` is a first-class `ModelSpec` field and the isotonic variant is one
this file records having measured, so **one promoted calibrated champion plus
`--explain` stops the loop.** Found by writing the first test for that refusal
branch, which had none. Guarded at the source, not by widening the catch.

**3. `catalog` counted provider spellings and called them markets.** "56
distinct market(s) quoted, of which 4 modelled" - the table has always been
keyed by *provider* market key and the summary dropped the qualifier. That
doubles exactly the number a reader cares about and leaves the rest alone,
since both providers ship what we model and only cloudbet ships the long tail:
`h2h` + `soccer.match_odds/period=ft` and `totals` +
`soccer.total_goals/period=ft` are **4 keys for 2 markets**. It also disagreed
with `service`'s own coverage line for the same league on the same day (`epl
2/6 modelled`) with nothing to reconcile them.

**4. `champion` describes a window change and the window is not what changed.**
This file already says *"every window experiment here is partly a priced-era
experiment and does not look like one"*. Measured, it is stronger than partly:

| spec | train rows | with a price | from |
|---|---|---|---|
| champion, expanding | 6270 | **1098 (18%)** | 2005-09-30 |
| challenger, 2800 | 2800 | **1098 (39%)** | 2015-01-12 |
| challenger, 3800 | 3800 | **1098 (29%)** | 2012-04-06 |

**The same 1,098 priced rows in all three.** The shorter window adds no price
information whatever - it only removes rows that have none. Both quarantined
la_liga totals challengers are *dilution* experiments wearing a window label,
on the report where a human decides whether to keep pursuing the idea.
Reported, never corrected: which experiment it is remains Section 10's
judgement call, and this is the number that judgement needs. `champion` was
also the one caller of `_fit` with no blind-column check at all, which is how
it stayed invisible.

**5. The warning we replaced was still being printed.** This file records
sklearn's all-NaN-column warning going unread for weeks and the fix being that
`backtest` and `clv` say it themselves. Both halves shipped and only one was
finished: `gate epl` printed **five raw warnings** above a report that already
contained the fact, and their count corresponds to nothing a reader can check.
A channel that always has something in it is a channel nobody reads - and this
project made a real finding by reading the gate's stderr. Scoped to the one
message; a blanket filter would swallow the next warning, which is the one
nobody has read yet. It took two passes: `SimpleImputer` warns from
`transform` as well as `fit`, so wrapping the fit alone removed half and
looked done.

**6. The phase panel padded the market and not the label**, so the combined
`league/market` ran 18 to 29 characters and every column after it went ragged
- in the one panel a human scans to see which market is furthest along. Width
taken from the rows, not a literal.

**7. And Phase B was rehearsed, which is the one that found nothing.** Phase A
is projected to exit into it in early October with no production rehearsal.
The four bankroll-mutating sites - two in `predict._log`, two in `settle.run` -
were reached by **no test at all**, and `test_settle.py` monkeypatches
`record_bankroll_event` to a no-op, so the money was deliberately excluded
from the settlement tests. Five rehearsals now run the real code against the
real schema:

| | ledger | also asserted |
|---|---|---|
| stake | 1000 -> 990 | the stake leaves at STRIKE, not at settlement |
| win | 990 -> 1020 | `gate.ledger_from` independently reads +200% ROI |
| loss | 990 stays | the stake already left; a loser moves nothing further |
| **void** | 990 -> **1000** | and `ledger.bets == 0` - not a resolved wager |
| reset | 50 -> 1000 | logged as a row: `[open, stake, reset]` |

The void case is the one this file predicts fires first, and until 2026-08-28
it was structurally unreachable. **The money path is correct in all four
settlement states** - a negative result, and the one worth having before real
stakes rather than during.

**Coverage 82% -> 83%**, `settle` 75% -> 90%, `predict` 46% -> 57%.
**852 tests, lint clean.**

### Six more, and half of one explanation was a calendar fact (2026-08-28, fourth pass)

**1. Section 19's primary criterion stated its unit 100x wrong.**

```
mean drift on picks +0.00040 probability points
```

That is a probability. 0.00040 is **0.040 POINTS**. CLAUDE.md's own prose has
always had it right - *"the line really does move toward these picks, by 0.1
to 0.25 probability points"* beside a table of raw probabilities - which is
what made the output findable. The field comment on `mean_drift_on_picks` said
"in probability points" too, so the renderer was believing its own
documentation.

`odds.probability_points` exists for exactly this, created after two different
quantities were both called "edge" with a `%`. It was one module's helper then,
and the module that outranks all of them was not using it. Drift, interval and
vig all move together, because the panel's closing sentence compares them:

```
mean drift on picks +0.040pp
vig on those picks  +0.809pp per outcome - the drift does NOT clear it
```

The finding is now visible in the output instead of requiring arithmetic.
`gate` carried its own `:+.5f` for the same interval and now shares the render.
**Nothing pinned either format**, which is why they could be wrong.

**2. And half of one Section 16 explanation was a calendar fact counted
twice.** Every sentence on the live bundesliga board led with rest and named
the two rest figures in opposite clauses:

> "mainly because of a well-rested away side ... **despite** a well-rested home
> side"

Both teams play the same matchday, so `rest_days_home` and `rest_days_away` are
usually the **identical number** - identical on 6 of 10 live fixtures, and
correlated **+0.9960** over 6,261 training rows, tighter than the elo pair this
file already documents at 0.9934.

| per class, live board | gross share | cancels | rank |
|---|---|---|---|
| Home | 39% | 87% | 1st and 2nd |
| Draw | 41% | 78% | 1st and 2nd |
| Away | **49-62%** | **100%** (net -0.0004 of 1.579) | 1st and 2nd |

**Over half the stated explanation was worth nothing.** `MIN_SHARE` already
exists to stop a negligible contribution being named; the pair defeated it by
splitting one negligible NET into two large halves, so the fix lets that guard
see the right quantity rather than adding another. Summing is **exact** - the
SHAP identity holds term for term, asserted to 1e-12 - and **no probability
moves**, which is the line the elo finding drew between Section 16 and Section
10.

`rest_days` only, measured not assumed: `elo`, `form_points`,
`form_goals_conceded`, `matches_played` and `consensus_prob` were identical on
**0 of 10** fixtures. Two things the first attempt got wrong, both caught by
running it: the check compared `Contribution.value`, which is STANDARDIZED, and
the two columns have their own scales (sd 14.29 vs 14.03), so one number
written twice compared unequal and the collapse never fired; and two imputed
values are two absences rather than one value twice.

**3. The market half of an outcome's identity was tested by nothing.**
`first_observation_per_outcome` keys on (event, market, outcome) and its
docstring says why - `dashboard`'s calibration curve pools markets, and a
collapse there "would look exactly like correct deduplication". It read
`row.get("market_key")`, and **no fixture in `test_status.py` supplied the
column**, so every row keyed on None. Subscript now; three tests went red
immediately, which is the third time today that a fixture not shaped like
production turned out to be exercising nothing.

**4. `min(point)` is the smallest line, not the opening one.** Correct today
only because an event carries exactly one line with an opening price - verified
across nine leagues, **25,450 handicap events, zero ambiguous** - and nothing
enforced it. A second opening row would have picked a line the bet was never
struck at and mislabelled every training row for that fixture. `HAVING
count(DISTINCT o.point) = 1` makes the ambiguous case a dropped event instead.

**5. Two readers, one word, 52% apart.** `bets_from_archive` claims "the same
selection rule the backtest uses ... so this table describes the strategy that
was actually measured". The rule is the same; the population is not -
**7,888 bets against 5,205**, because `backtest._simulate` is handed
`probs[priced]` only. Neither is wrong and the docstring was; no arithmetic
moved, and the panel now names its population. The wider set is the closer of
the two to production, since Pinnacle is not on the live board at all.

**6. The orphan sweep is now a test.** It found `explain`, then
`unresolved_team_names`, then `db.current_champion`, each on a hunch months
apart. Run again it found `OddsSourcePool.available`, deleted. Framework-called
functions are excluded by decorator; the test asserts the sweep found the
package at all.

**863 tests, lint clean.**

### Why the non-price half is worth nothing, measured rather than inferred

**The `blend` result is this project's most consequential finding and it has
never had a mechanism.** Nine of eighteen combinations give the model zero
weight; the file explains it as *"everything non-price it carries is worth
~zero on top of a price"*, which is the observation restated. Chasing the rest
collinearity above produced the number behind it.

**Correlation of each non-price feature with `consensus_prob_home`, nine
leagues, full archive:**

| league | `elo_diff` | `elo_expectation_home` | `form_points_home` | `rest_days_home` |
|---|---|---|---|---|
| epl | **+0.933** | +0.931 | +0.461 | +0.010 |
| scottish_prem | **+0.934** | +0.928 | +0.458 | -0.001 |
| la_liga | +0.926 | +0.921 | +0.441 | +0.005 |
| bundesliga | +0.925 | +0.922 | +0.442 | +0.013 |
| serie_a | +0.919 | +0.919 | +0.447 | +0.004 |
| ligue_1 | +0.913 | +0.909 | +0.422 | +0.006 |
| efl_champ | +0.833 | +0.831 | +0.371 | -0.011 |
| efl_league_one | +0.805 | +0.803 | +0.380 | +0.008 |
| efl_league_two | **+0.741** | +0.739 | +0.363 | +0.017 |
| **mean** | **+0.881** | +0.878 | +0.421 | **+0.005** |

**Elo is the price.** At +0.88 pooled and +0.91 to +0.93 in the five top
flights, roughly **78% of Elo's variance is already in the consensus** - 86% in
the top flights. There is almost nothing left for it to add, which is exactly
what `blend` measured and could not explain. Form is a much weaker echo of the
same thing at ±0.42.

**Three things follow, and the third narrows the search.**

1. **The lower tiers are where Elo is most independent** (efl_league_two
   +0.741 against epl's +0.933) - the thinnest markets, where an edge is most
   plausible. They also have the worst backtest results, so independence alone
   buys nothing.
2. **Rest is the only orthogonal column in the feature set** (+0.005), and its
   *difference* is orthogonal too: corr(rest_home - rest_away, price) is
   **-0.0009 pooled**, every league inside ±0.04, nonzero on 25-69% of fixtures
   with an sd of 1.2 to 4.1 days.
3. **And no feature needs adding for it.** A linear model given both columns
   already spans level and difference: `c_h·r_h + c_a·r_a` is
   `(c_h+c_a)/2·(sum) + (c_h-c_a)/2·(difference)`, and the fitted coefficients
   (-0.0669, +0.0845) give a **level** weight of +0.0088 and a **difference**
   weight of -0.0757. **The model already learned to use the difference and
   ignore the level** - while Section 16 was reporting the level as half the
   explanation. Model right, explanation wrong, which is precisely the line
   between Section 10 and Section 16 that this file keeps drawing.

**What it means for the standing search.** CLAUDE.md's rule is to screen a
candidate by asking whether the line already moves with it. This is that
screen applied to the features already in the model, and it says: **a better
team-strength rating cannot help, because any such rating will correlate with
the price the way Elo does.** Six public-data candidates have now failed; this
explains why the first of them was never going to succeed, and rules out the
obvious next one before it is built.

### Reading the suspect log, which nobody had (2026-08-28, fifth pass)

**Section 4's outlier gate has logged 102 genuine entries since its own `point`
fix and not one had been read.** CLAUDE.md records the fix and the 42 phantoms
it removed, and stops there. Reading the 102 found two defects, one of them in
the model's most important feature.

**1. Three prices that are not a book became confident probabilities.**
`remove_vig` normalises whatever it is handed to sum to one, and
`_fair_probabilities` had no bound on what it would hand over - so a set of
prices implying **265%** de-vigged into a clean-looking opinion and was
averaged into `consensus_prob_*` at the same weight as a real book.

The tell in the log was two exchanges moving one selection in **opposite
directions** on one fixture at one instant. Per book on that tick:

| book | overround | implausible |
|---|---|---|
| every traditional bookmaker | 1.05 - 1.135 | **0** |
| `betfair_ex_uk` | 1.320, 1.475, 1.708, 1.794, 2.105, **2.655** | 6 |
| `smarkets` | 1.160, 1.168 | 2 (a thin EFL market, plausible) |

An exchange quotes best-available, so an unmatched selection sits at the far
end of the ladder and the three "prices" stop being one market.

**The bound is 1.30 because the archive decides it.** Of **463,051** complete
h2h books it excludes **seven** (4 williamhill, 1 each bwin/vcbet/interwetten -
anomalies in their own right), and the benchmark book's own maximum is
**1.113**, so `market_prob_*` - the yardstick every published number here is
measured against - cannot be affected at all. A bound at 1.15 would have taken
442, some of them real 2000s margins on lower-league fixtures.

Verified both ways: `backtest epl` is unchanged to the digit (5,205 bets, ROI
-2.28%), and on the live board `books_priced` is now exactly one below the
board count on the six affected fixtures. **Dropped, not repaired** - a book we
cannot read is one we have not observed.

The effect on today's numbers is small: median **0.79pp** of consensus shift on
**8%** of fixtures, diluted across 18-20 other books. It stops being small the
moment a stake is sized from it.

**2. And the gate's own threshold was mis-scaled for the market it graded.**
40% of a 1.09 favourite is an enormous move; 40% of a 167.0 correct-score line
is a Tuesday. The same 102 entries in probability points:

| | flags | min | median | max |
|---|---|---|---|---|
| h2h and h2h_lay | 52 | **8.43pp** | 32.41pp | 64.35pp |
| micro-markets | 50 | **0.47pp** | 2.90pp | 33.78pp |

A **5pp** floor keeps **52 of 52** flags on markets this system models - with
margin below the smallest - and drops **39 of 50** long-odds flags no human
would act on. Both bars are required rather than either, so a huge relative
move at long odds still flags when it is also a real probability move.

**The rule this pass produced:** a log nobody reads is a guard nobody has. This
project has fixed "a guard described but not invoked" four times; this is the
next form of it - **a guard invoked, writing to a table, with no reader** - and
the two defects had been sitting in plain rows for two days.


### The board's largest edge was its least informed pick (2026-08-28, sixth pass)

Found by running `dashboard` and reading the top of the list rather than the
bottom. The single largest claimed edge on the live board, ranked first of
about 300 candidates:

```
bundesliga:2026-08-29:elversberg:leverkusen Away (h2h)  1.63  +17.3pp
    edge +17.3pp at 1.63, but this price band has only 2 settled outcome(s)
    - no track record to earn a tier from
```

**Elversberg carry zero rows in the archive.** They are promoted, the
2026/27 Bundesliga file is still unpublished, and they are the one club this
file's Known Issues already names. Probed rather than assumed:
`match_results` holds **0** rows for `Elversberg` and **0** for `SV 07
Elversberg`, against 714 for Leverkusen and 800 for Ath Bilbao.

So Elo and every form column on that fixture sat at their imputed defaults
and the only real input the model had was the price.

**`features` sets a flag for exactly this** - `insufficient_history`, True
when a club has fewer prior results than the form window, with a comment
saying it is "flagged rather than dropped: the caller decides, and either way
the reason is visible (Section 2)". `predict` reads it, emits

```
bundesliga:2026-08-29:elversberg:leverkusen: a team has no form history -
predicted, but outside the distribution the model was trained on
```

into the tick log, and **discards it**. It is not stored on the prediction,
so Section 15's recommendation panel - the one place in this system where a
guess costs money - could not say it. The panel's only caveat was about the
**price band**, which is a fact about the price and sent a reader to look in
the wrong place.

**They do not land at the top at random, and that is the mechanism.** With
the non-price half of the feature set defaulted, the model's disagreement
with the price is largest exactly where it knows least. **Third occurrence:**

| fixture | claimed | once the club had a history |
|---|---|---|
| Coventry, `epl` h2h Draw | **63.9%** | 26.7% - the market's own number to 3dp |
| Paderborn, `bundesliga` totals | top-ranked | fell **12.1 points**, out of the visible list |
| Elversberg, `bundesliga` h2h Away | **+17.3pp**, ranked 1st | still promoted; capped rather than ranked |

**Invisible today and not tomorrow.** Every tier on the board currently reads
`insufficient-data` because no price band has a track record yet, so nothing
was being recommended anyway. Once bands fill - projected October, which is
when Phase A exits into staking - a band with a **perfect** record would lift
this pick to bettable, because the band is a claim about the price and
nothing was asking about the fixture. Same shape as Section 12's void state:
dormant while Phase A stakes nothing, live on the first day it matters.

**Stored, following `market_probability`'s precedent exactly**, and for its
reason: the panel needs what the model knew at prediction time and it cannot
be recovered downstream. Recomputing it in `confidence` would need the
feature row - the same reason `explain` could not live in `dashboard` - and
would put the accumulation semantics (per league, prior to kickoff) in a
second place, which is rule 3 waiting to happen.

Three details that are decisions:

- **Nullable, and NULL caps.** Rows predating the column read "not
  recorded", which is not "had history", so they cap too - the
  `Breaker.tripped` rule - **with their own sentence**, because the two are
  different facts. It is transient by construction: `picks_from_open` drops
  fixtures whose kickoff has passed.
- **`assess` takes it as a REQUIRED keyword argument.** None caps, so a
  default would let a caller that forgot the argument silently cap every
  pick - a panel that recommends nothing, ever, and looks careful doing it.
  That failure is worse than the one being fixed and has no symptom.
  Forgetting is now a `TypeError`. It cost 14 existing test call sites,
  which is the point: they were asserting a fixture property they never
  stated.
- **The two caps do not borrow each other's reasons**, with a test. Merging
  them would send a reader to the price band for a problem that is in the
  fixture.

**And one thing checked and found correct, recorded because it looked like a
defect.** The same probe showed **four** live event keys for that fixture -
`elversberg:leverkusen` (21 books), `elversberg:bayerleverkusen` (20),
`sv07elversberg:leverkusen` (1), `sv07elversberg:bayerleverkusen` (1) -
which reads as Leverkusen splitting as well, a club the archive *does*
carry. Filtered to the most recent tick, only the first and third were
written: the `bayerleverkusen` keys are residue an alias already merged.
`reconcile`'s "2 fixtures, 2 book prices lost per tick" is exact. **Counting
keys without asking whether they are still being written to is the residue
mistake this file records three times**, and it caught the reader this time
rather than the report.

### The seventh pass: a log with nothing in it, a loop running last week's code, and one market on a sixth of the evidence (2026-08-28)

Three findings, all from reading output against a fact the codebase already
held. The first two are fixed in code; the third is the data, and the useful
part is knowing which.

#### 1. Section 4's outlier log has 204 rows and at most 7 could matter

The gate flags a price that moves more than 40% AND more than 5pp of implied
probability. It has run since Phase 10 and grew by roughly a hundred rows a
tick. Sorted by what actually produced them:

| rows | source |
|---|---|
| 43 | `betfair_ex_uk` h2h |
| 41 | `betfair_ex_uk` h2h_lay |
| 10 | `smarkets` h2h |
| 103 | cloudbet micro-markets - goalscorer, correct score, team totals, corner and booking lines |
| **7** | cloudbet `soccer.total_goals`, the only rows that could be actionable |

**The 94 exchange rows are not price moves.** An exchange quotes
best-available, so a selection nobody is offering sits at the far end of the
ladder and the three numbers stop being one market. Measured across 218
betfair h2h events in the working database, the worst overround is **2.8127**
- every one of Eintracht Frankfurt v Augsburg's three outcomes priced at
1.06-1.08 - where the worst traditional book on the same board is 1.1413.
`features._fair_probabilities` already refuses those quotes; the outlier gate
was comparing them against their own previous ladder top and calling the swing
a 318% price move.

**The 103 cloudbet rows are markets nothing consumes.** No `MarketDefinition`,
so no model, no prediction, no settlement.

So the gate is scoped to selections this pipeline actually consumes: a
modelled market at a book whose own prices sum to a plausible overround. An
incomplete book sums LOW and is kept, which is the safe direction - this
excludes prices that cannot be read, and must not exclude ones we simply have
not seen all of.

**Both clauses are needed, and the reason is in the calibration.**
`DEFAULT_MIN_PROBABILITY_SHIFT` was chosen because 5pp "keeps EVERY flag on a
market this system models" - 52 of 52. But 41 of those 52 were `h2h_lay`,
which is not a modelled market at all. Dropping only the micro-markets would
have left exactly the rows the calibration got wrong, looking cleaned.

**"At most 7" and not "7", which is the finding inside the finding.** The log
records the market and not the LINE, so it cannot say which of those seven
were Over/Under 2.5 and which were 4.5 - joining them back to `odds_quotes`
returns two candidate lines for every one of them. `consecutive_price_changes`
has partitioned on `point` since its own fix; the *log* never wrote it down.
Third time this project has found the same shape: the line is half the
question, and a reader that omits it cannot answer the question it appears to
answer.

#### 2. The loop was running code committed before it started, and nothing said so

`service status` read RUNNING, both clocks recent, cadence correct. All true,
and all blind to this: **a Python process loads its modules once.** Every fix
committed after it started is in the repository and not in the loop, and the
ticks keep landing through last week's bug.

Not hypothetical here. The loop has been up since 2026-08-25 and this checkout
has 129 commits waiting on a remote. The one thing that would have said so -
the startup banner - goes to `logs\service.log`, which is rule 4: a log nobody
reads is a guard nobody has.

The heartbeat now carries the revision. It is the only row a long-lived
process writes often, so it is the only place that can answer the question,
and the panel prints:

```
  code             loop on be71062, checkout on 0817ddd - RESTART to pick up the difference
```

**Unknown stays unknown.** A loop that never stamped a revision - one started
before this existed, or one not running at all - reads "has not said which
revision it is on", never "matching". None is not equality, for the same
reason None is not False everywhere else in this project.

#### 3. Totals is graded on a sixth of the evidence h2h gets

Counted on the live board, books quoting a *complete* market for an upcoming
fixture:

| market | distinct books | per-fixture average |
|---|---|---|
| h2h | 22 | 13.3 (scottish_prem) to 20.4 (efl_champ) |
| totals @ 2.5 | **6** | **2.3 (bundesliga) to 5.0 (efl_league_two)** |

**Verified in the provider's own raw payload, not inferred.** One stored
the-odds-api response carries 21 books under `h2h` and **5** under `totals`.
Cloudbet adds the sixth. This is the provider's coverage, not a normalisation
bug on our side.

Two consequences, and the second is the one that matters:

- **Bundesliga totals sits on the floor.** `predict` refuses a fixture priced
  by fewer than three books, and bundesliga averages 2.3 the-odds-api books
  plus cloudbet. The tick of 2026-08-28 07:33 logged it as *5 refusals in one
  market*: `predict[totals]: 10 outcomes logged; 6 note(s): 5x only N book(s)
  price the full market` - against 27 outcomes for the same league's h2h.
- **Phase A's 200-outcome bar arrives on totals weeks after h2h.** A round of
  a 20-team league is 10 fixtures, so h2h accumulates 30 distinct outcomes a
  week and totals 20 - before the refusals. Both markets entered Phase A
  together and they will not leave together, and "Phase A exits early October"
  is a statement about h2h.

There is nothing to fix in code. It is recorded so the totals numbers are read
as a thinner consensus rather than as a weaker model, which is the same
distinction the priced/blind fold split had to make about La Liga.

#### 1b. And 71 of the 94 survivors were the match happening

Reading the 94 that survived the two clauses above: **71 are on fixtures that
had already kicked off.**

```
unibet_uk    Brighton  2.10 -> 1.01    epl:2026-08-23:...:astonvilla
betfair_sb   Draw      3.60 -> 101.0   the same fixture
betano_uk    Draw      3.70 -> 15.0    the same fixture
```

A book collapsing a price to 1.01 or blowing it out to 180 in play is the
market working. It is also, precisely, a quote nothing downstream reads:
`predict` takes a 72h FUTURE window, so an in-play price is never a feature,
never a pick and never a settlement. Same test as the other two clauses - is
this a selection the pipeline consumes - so it belongs beside them.

In SQL, where the join to `events` already exists, so thousands of in-play
rows never cross into Python to be discarded. **23 flags a week remain**, all
pre-match, on modelled markets, at readable books. That is a log a human can
read.

#### 4. Three copies of the function that decides event identity

`registry._slug`, `canonical._slug` and `models._slug` were byte-identical,
and `registry`'s carried a docstring asserting it was "the same normalization
build_event_key uses". True, and enforced by nothing.

Had either drifted, every alias would have kept matching the registry's
spelling and none would have matched the event key it was meant to merge -
silently, on the one quantity this system keys quotes, predictions,
settlements and results on. Rule 3 on the worst possible subject.

One public `models.team_slug` now, three call sites, and a test that fails if
a second definition appears anywhere in the package.

**Not changed, deliberately: it still does not fold accents.** "Málaga" and
"Malaga" slug differently, which is why `config/registry.yaml` carries five
explicit alias entries for exactly that ("Alavés", "Atlético Madrid",
"Deportivo La Coruña", "Málaga", "1. FC Köln"). Folding would shrink the
registry and change event identity for every accented club already stored -
the higher-risk path for a benefit the alias layer already delivers.

#### And one stale claim corrected

CLAUDE.md's open-issues section said the 6 duplicate Phase A rows "inflate the
Phase A resolved count by 6 of 200". **They do not.** `status.summarize` counts
`first_observation_per_outcome`, keyed on (event, market, outcome) - so the 9
rows under duplicate idempotency keys collapse to **3 outcomes**, which is what
they would have counted as anyway. Measured, not reasoned:

```
rows under a duplicated idempotency_key   9
distinct (event, market, outcome)         3
```

The duplicates are still residue and still the user's call to delete. They are
simply not costing anything, and the entry said they were.

### The seventh pass, continued: two entry points with no test, and a column counting two things (2026-08-28)

Three more, found by looking at where coverage was thinnest rather than by
reading output — on the argument this project has already proved twice, that
its costliest defects live in code no test executes.

#### 5. The guard in front of every Phase A row had never been run by a test

`predict.run` was **57% covered**, and the uncovered part was its middle: fit
the champion, load the fixtures, build the boards, apply the three-book floor,
predict. Every piece around it had tests — `picks_for`, board freshness,
idempotency keys — and the function that composes them had exactly one, for a
refusal that returns before any of that runs.

The floor is the piece worth pinning first. Two books is not a weaker
consensus, it is **a prediction with its main input missing**: the imputer
fills the training median and the model returns a confident number off a
blank, which Section 2 forbids by name. And it fires for real — the tick of
2026-08-28 07:33 logged **five** of these on bundesliga totals, which averages
2.3 the-odds-api books against h2h's 18.

Pinned in both directions, because a guard that refuses everything and a
broken pipeline produce the same output: two books refuses and names the
fixture, three books predicts and says nothing.

One thing the fixture had to get right, recorded so it is not rediscovered:
the synthetic archive needs **all three labels present**. `i % 3` / `(i+1) % 3`
never produces a draw, and a two-class model against a three-outcome
definition surfaces as `zip() argument 2 is shorter than argument 1` — which
names nothing a reader would connect to the cause.

`predict.py` 57% → 83%.

#### 6. And the three-state backfill, at the layer that writes the row

`backfill.py` was **48% covered** and the uncovered part was the whole of
`backfill()` — the branch deciding whether a season reads as stored, as not
published yet, or as a failure. Three different `ingestion_runs` rows, and the
middle one is live on this machine on every tick: the Bundesliga 2026/27 file
returns HTTP 300 and will until the season starts.

`BackfillOutcome`'s own docstring already records `cycle` collapsing that
middle state into "refreshed", logging `season 2627 refreshed` every tick for
a season that does not exist. This is the same distinction one layer down,
where the audit row is written, and it was resting on nothing.

Five tests: not-published is `skipped` and exits 0, an outage is `failed` and
exits 1, a stored season says `success`, **one bad season does not stop the
ones after it**, and an automatic backfill does not stamp `manual` on the
trail. The last two are why `BackfillOutcome` carries three tuples instead of
an exit code, and neither had a test.

`backfill.py` 48% → 94%.

#### 7. One column, two populations, and no way to tell which

The catalog's `books` column reads **6** against `soccer.total_goals/period=ft`
— a Cloudbet key that exactly **one** book quotes.

It is not wrong. On a translated row the count is deliberately the CANONICAL
market's books across every provider key mapping to it, because the per-key
number would put "1 book" next to "modelled" on a healthy row and raise a
false alarm about the exact thing the column was added to detect.
`_canonical_books` says so, at length.

What it does not do is say so **where it is read**. Two rows in one column —
`soccer.total_goals/period=ft 6` and `soccer.correct_score/period=ft 1` —
count different populations, and nothing in the header or the rows
distinguishes them. Measured against the store:

| provider key | that key's books | canonical market's books |
|---|---|---|
| `h2h` | 21 | 22 |
| `totals` | 5 | 22 → n/a, 6 for totals |
| `soccer.total_goals/period=ft` | **1** | **6** |
| `soccer.correct_score/period=ft` | 1 | — untranslated |

Three lines under the table, printed only when a translated row is on it. The
rule this keeps landing on: one number answering two questions is stable only
while nothing forces them apart — and a reader comparing two rows is exactly
what forces them apart.

#### A guard that did travel, for once

`service status` gained a `code` line this pass, and `dashboard` shows it too
— without a second change, because the dashboard *composes* `service.render`
rather than re-rendering health itself. Worth recording next to the defect it
is the counterexample to: `dashboard` shipped without `--interval` and
reported `stale after 3.0 h` against a 28-hour loop, precisely because that
panel was assembled twice. Composition is why the same mistake could not
happen here.

### Getting the loop off the laptop, and the four things measuring it changed (2026-08-29)

The user cannot keep a laptop open for weeks and asked for real uptime. The
answer was not a bigger machine.

#### The reframe: it is a cron job wearing a daemon's costume

**One tick is ~8 minutes of work every 28 hours. The process is awake 0.5% of
the time.** It became a daemon only because it started life on a machine that
was already on. Renting always-on compute for that is renting a warehouse to
store one box.

#### 1. TimescaleDB was the only thing standing in the way, and it was buying nothing

`CREATE EXTENSION timescaledb` blocks almost every managed Postgres. Every
hypertable here is time-partitioning an append-only table and the largest is
under a million rows — Postgres does not need partitioning at this size.

What it *cost* is already in this file: a hypertable requires the partitioning
column in every unique index, which is exactly why
`UNIQUE (idempotency_key, predicted_at)` against a `now()` default could never
collide and one prediction was logged fifteen times.

Optional now, and **probed rather than assumed** (rule 12). A throwaway
`postgres:17-alpine` with no extensions: schema applies, exit 0, 15 tables, 18
triggers, `test_db_integration` **38 passed**.

#### 2. cron cannot express 28 hours, and daily is over the cap

Daily is **540** the-odds-api credits a month against **500**. Restating the
interval in a crontab would also put this system's most consequential
operating parameter in a second place — the defect this repo has now found
three times.

So the schedule fires every 4h and *asks*: `run --once --if-due` ticks when
`_seconds_until_due` says so and exits 0 otherwise. Not-due exits 0
deliberately; a non-zero exit would paint most runs red until nobody reads the
red.

#### 3. The irreplaceable data is under two megabytes

| table | size | |
|---|---|---|
| `historical_odds` | 680 MB | free re-download |
| `odds_quotes` | 369 MB | re-accumulates |
| `match_results` | 53 MB | free re-download |
| `raw_payloads` | 42 MB | reconstruction material |
| **predictions, settlements, phases, bankroll, model versions** | **~1.5 MB** | **nothing can re-derive these** |

So `migrate.py` does not ship 733 MB over a wire to save one `backfill` run.
It moves ~145k rows and prints the backfill command.

**Rehearsed against a throwaway plain Postgres: 144,853 rows in 12.6 s**, row
counts and float sums identical on both sides, `service status` and
`status epl` rendering the same numbers from the target, a second `--apply`
copying zero.

**And the rehearsal paid for itself on the first attempt.** It failed on
`predictions` with `incorrect binary data format ... column
insufficient_history`. This store grew that column by `ALTER TABLE`, which
**appends**; a database built from `schema.sql` gets it from `CREATE TABLE`,
in the middle. Binary `COPY` is **positional**. It failed loudly only because
the types happened to disagree — **two `TEXT` columns swapped would have
copied silently into the wrong fields**, on the one table nothing can
re-derive. It copies by column NAME now, and names any column the target lacks
rather than dropping it quietly.

#### 4. And the growth number, which was the one real surprise

The plan said `odds_quotes` "refills with dead weight and re-crosses 500 MB in
months". Measured:

| | per day | per month |
|---|---|---|
| every market (the default) | ~30,000 rows, 19 MB | **~570 MB** |
| consumed markets only | ~5,700 rows, 3.5 MB | ~105 MB |

**The default spends the entire free tier inside a month, starting empty.**
Right about the fix, wrong about the urgency — which is the argument for
measuring a rate rather than describing one.

`BB_STORE_UNMODELLED=0` normalises only what a model, prediction or settlement
reads. **Off by default, and that is the load-bearing half:** `catalog` reads
those rows to answer "what could we model that we do not", which is how the
Asian handicap opportunity was found — 28,944 archive rows behind a market
nothing translated. Taking that from the machine that *has* the disk, to solve
a problem that machine does not have, would be the trade this project keeps
refusing. The workflow sets it; nothing else does. `raw_payloads` keeps the
provider's original response either way, and the dropped count prints on every
tick.

#### 5. Three defects in the migration work, found by auditing it an hour after writing it

The same reading pass, turned on the code from earlier the same day. All three
are this project's existing rules, re-broken by the person quoting them.

**`migrate.CONSUMED_MARKETS` was hand-copied, and was already wrong.** It
listed four keys; `canonical.MARKET_ALIASES` has six — `ML` and `Totals` are
odds-api.io's spellings. That connector is dropped from `odds_providers` today
and CLAUDE.md records it as "one registry line away from returning", at which
point the migration would have silently dropped every quote it produced: no
error, just a `market_key IN (...)` that does not name them. Derived from the
alias table now, with a test that fails if they drift.

*Rule 3, committed by a file that quotes rule 3 in its own docstring, on the
day the rule was re-learned from `_slug` living in three modules. It is not a
rule you learn once.*

**The scheduled deployment was the only configuration the quota guard
skipped.** `--once` bypasses the budget check, correctly: a human asking for
one tick is not a rate. But `--once --if-due` is a scheduler firing six times
a day forever — a rate by any definition, and the only configuration nobody
watches. Add a tenth league or a third market and the-odds-api's 500/month
would be blown with no refusal, in the one place no human reads the output.

*Phase 10's lesson, in the module that learned it: a guard that passes the
case its own documentation warns about is worse than no guard, because it is
trusted.*

**The CI readout was also the verdict.** `service status` exits non-zero when
the watchdog is unhappy — right for a supervisor, wrong as a job's last step.
It put "the tick failed" and "the watchdog is unhappy" under one red X, and it
would have gone red on its very first run: against a database where autopilot
has never been toggled, `NEVER_STARTED` is not healthy, so a workflow whose
tick worked perfectly would fail on its debut and teach the reader to ignore
the colour.

*One signal answering two questions is stable only while nothing forces them
apart — and a scheduled run forces them apart on its first execution.*

**And one guard added rather than fixed:** `PLAN` is hand-written while
`schema.sql` is the source of truth, so a table added later would be silently
left out of every migration. 15 tables, 12 copied, 3 excluded with a stated
reason; a new one now forces a choice. Third time this rule has become a test
instead of a sentence, after the registry/translator/fetcher trio and the
single `team_slug` definition.

### The connectors threw records away and told nobody (2026-08-29)

`football_data`, the archive connector, has always returned its skips, and
`backfill` has always printed them — "Section 4: a refusal to record is
reported, never absorbed into 'there was nothing there'". **The three
connectors that feed the live loop did neither.** All three silently
`continue` past a fixture whose kickoff will not parse or whose team name is
missing:

```python
if commence is None or not home or not away:
    continue  # cannot identify the fixture; skipping beats guessing
```

Skipping does beat guessing. Skipping *quietly* is the problem.

**What it costs, concretely.** If the-odds-api changed `commence_time`'s
format tomorrow — it supplies **21 of the 22 books** on the board — every
event would be dropped. `ingest` prints "stored 0 new quote(s)". The tick is
recorded `success`. The watchdog reads RUNNING. And `predict` refuses every
fixture for want of a three-book consensus, **which reads as thin coverage
rather than as a broken parser** — a misdiagnosis the data would actively
support, on an unattended loop, with the same shape as the monthly-cap defect
Phase 10 already found: silence that looks like health.

`Source.last_skipped` is a `Counter`, cleared per fetch, filled by reason:

| reason | means |
|---|---|
| `unparseable kickoff` | the format changed, or the provider sent junk |
| `missing team name` | the fixture cannot be identified at all |
| `bookmaker with no key` / `market with no key` | structure changed |
| `outcome missing a name or a price` | an incomplete selection |
| `quote failed validation` | Section 22's bounds refused it at construction |

**A suspended selection is deliberately not counted.** It is a real market
state, not a malformed one, and it happens thousands of times a tick — it
would bury every reason that means something under the one that never does.
That distinction is the same one `Breaker.tripped` and `Criterion.met` make:
"there is nothing here" and "I could not tell" are different facts.

`ingest` prints it, because a counter with no reader is a guard nobody has —
rule 4, which this project has now had to apply to its own new code twice in
one day.

**All three connectors, including the one that does not run.** `odds_api_io`
is out of `odds_providers` and CLAUDE.md calls it "one registry line away from
returning". Fixing only the two that run is exactly how the gap comes back
with it — and that is not hypothetical: `migrate.CONSUMED_MARKETS` shipped
that same morning missing this provider's two market spellings, on that same
reasoning, and had to be corrected an hour later.

The counter argument is optional on every parser, so no existing caller or
test changed.

#### 6. And then the outlier gate fired zero times, which is its own finding

The three clauses added earlier took Section 4's gate from 206 flags a week to
23. All 23 were exchanges — 19 betfair, 4 smarkets, **zero traditional books**
— which is the shape of a filter that has not finished.

**The incoherent side of a price move is usually the OLDER one.** Betfair's
Brighton–Leeds h2h:

| observation | overround | prices |
|---|---|---|
| previous | **1.7150** | Home 1.78, **Draw 1.08**, Away 4.40 |
| current | 1.0507 | Home 1.82, Draw 3.65, Away 4.40 |

A Draw at 1.08 implies a 93% chance of a draw. It is an unmatched ladder, not
a book. `_incoherent_books` checked the CURRENT tick, saw 1.0507, called the
book healthy, and passed through a "1.08 → 3.65 price move" that is the ladder
filling in.

The Python filter could never have been right: `ingest` only ever holds the
current tick. The bound belongs in `consecutive_price_changes`, where both
observations exist — a window sum over each book's prices at each rank, and it
*replaces* the in-memory version rather than joining it. Net less code.

**Then the gate fired zero times in a week, against 204 over its life.** Every
row it has ever produced was noise. That deserves stating plainly rather than
being reported as success, because a guard that never fires is a guard nobody
has. Two readings, and they are not the same thing:

1. A 40% **and** 5pp move, pre-match, at a readable book, on a market we
   model, is genuinely rare — in which case zero is correct and the gate is
   simply specific.
2. **The bars are calibrated on a population that no longer exists.**
   `DEFAULT_MIN_PROBABILITY_SHIFT` was chosen because 5pp "keeps EVERY flag on
   a market this system models" — 52 of 52. **41 of those 52 were the exchange
   lay ladder**, which is not a modelled market at all. The calibration set was
   four-fifths artefact.

The second is more likely, and it is deliberately **not** fixed here: what a
human wants to review is a judgement, not a measurement, and picking a new
threshold to make the log non-empty is how a guard becomes decoration.

The gate is not dead — `test_a_coherent_book_at_both_ends_is_still_reported`
fails if a real move at a real book stops being surfaced. It is specific, and
its calibration is now known to be stale. **Recorded as an open question for
whoever next wants that log to say something.**

#### 7. Zero was not the answer — the bar was above the maximum

The open question above got measured the same evening rather than left. Over
**3,128** consecutive price changes on the cleaned population — modelled
markets, pre-match, books whose own prices sum to a plausible overround:

| percentile | probability shift | relative move |
|---|---|---|
| 50% | 0.79pp | 2.3% |
| 90% | 2.01pp | 6.2% |
| 99% | 4.23pp | 12.8% |
| 99.9% | 5.91pp | 20.0% |
| **max** | 12.85pp | **33.7%** |

**The bar was 40%. The largest move that has ever happened is 33.7%.** Both
bars must clear, so the gate was not quiet — it was *structurally unable to
fire*, which is worse than no guard because it is trusted.

And the mechanism is the one already written down: the pair was calibrated
against 52 flags of which **41 were the exchange lay ladder**, a market this
system does not model. Four fifths of the calibration set was artefact, and
the bound it produced sat above the maximum of the real distribution. The
comment on the constant had said since Phase 1 that 40% was "a deliberately
loose starting bound — tuned once there is history". It was not loose. It was
unreachable, and the history to see that only existed once the population was
cleaned.

**20% / 2pp** — the ~99.9th percentile of each — gives 3 flags a week:

```
smarkets       Hull City    3.95 -> 2.62    (25.3% -> 38.2% implied)
betfair_ex_uk  Atalanta BC  3.25 -> 4.30
smarkets       AC Milan     3.20 -> 3.90
```

Real, pre-match, at readable books, on markets we model — and a review load a
human can carry. The percentile table lives in the constant's comment so the
next recalibration is a re-run rather than a guess, and the Hull City move is
now a test: **the gate being ABLE to fire is the property that was silently
lost**, and nothing had been watching it.

### The loop was dead for 24 hours and every indicator said nothing (2026-09-01)

`service status` opened with a stack trace rather than a readout:

```
psycopg.ProgrammingError: invalid URI query parameter: "pgbouncer"
```

`.env` had been updated with Supabase's connection block, and the version the
dashboard hands you under **Prisma** sets two variables:

```
DATABASE_URL="postgresql://...@...pooler.supabase.com:6543/postgres?pgbouncer=true"
DIRECT_URL="postgresql://...@...pooler.supabase.com:5432/postgres"
```

`SUPABASE_URL` — the migration target this project actually asked for, and the
correct session-pooler URI — was added alongside and is fine. But
`DATABASE_URL` is the *source*: the local container the laptop loop runs
against. Overwriting it pointed the loop at a pooler it cannot speak to, and
`?pgbouncer=true` is a Prisma parameter psycopg refuses to parse at all.

**The loop had been dead since 2026-08-31, roughly 24 hours.** `logs/service.log`
holds ~1,400 identical lines at 60-second intervals:

```
[2026-08-31 22:32:26] failed   no tick: ProgrammingError('invalid URI query parameter: "pgbouncer"')
...
[2026-09-01 04:52:46] failed   no tick: ProgrammingError('invalid URI query parameter: "pgbouncer"')
```

Every layer behaved exactly as designed and the result was silence:

- Phase 10's fourth defect fix retries the connection every 60s rather than
  sleeping the interval, because the usual cause is a container seconds from
  ready. Here the cause was permanent, so the patience became a treadmill.
- The heartbeat could not report it, for the reason this file has recorded
  twice already: **the heartbeat is a row in the database that is down.**
- `service status` reads that same database, so the watchdog could not run
  either. It did not report DEAD; it crashed with the identical error.
- The last row anything had written was a `skipped` tick from before the edit,
  so the newest state in the store was a healthy one.

The only witness was a log file, which is rule 4 — *a log nobody reads is a
guard nobody has* — with a new twist: this log was not merely unread, it was
**the only remaining channel**, because the layer that exists to be read had
been taken out by the same fault.

**The guard covers the half that has no error message at all.** `pgbouncer=true`
at least fails loudly. Strip that one parameter and port 6543 connects
**fine**, then breaks psycopg's automatic prepared statements later, per
query, intermittently — the failure mode `migrate.target_dsn` already warns
about in prose:

```python
raise SystemExit(
    f"{env_name} is not set. Put the Supabase SESSION POOLER URI in .env as..."
    "The session pooler, not the transaction pooler: psycopg promotes a "
    "repeated query to a prepared statement and transaction-mode pooling "
    "cannot carry those across connections."
)
```

Read the branch that message lives in: it fires when the variable is **not
set**. A variable that is set to the wrong thing walks straight past it. That
is rule 1 at its most literal — *a guard that is described but not invoked is
indistinguishable from a guard that found nothing* — and the description here
is unusually good, which is rule 2: **a comment is not a guard, and this
codebase's comments are good enough to be mistaken for one.**

`db.reject_transaction_pooler` now checks the value, and both DSN readers —
`connection_string()` and `target_dsn()` — route through it. It matches on the
string rather than on parsed conninfo, deliberately: the `pgbouncer` form does
not survive parsing, and it has to catch that one too.

### Finishing the migration found the trim had one writer, not two (2026-09-01)

With `SUPABASE_URL` finally supplied, the target turned out to be **half
migrated already** and stale: 2019+ archive for seven of nine leagues, and
live tables well behind (predictions 1,066 against 1,756 here, settlements 32
against 1,126). Topping it up was idempotent and uneventful. What the storage
audit found on the way was not.

**27% of the target's archive was `asian_handicap`** — 208,002 rows, ~79 MB on
a 500 MB tier, for a market the loop **cannot use**: not in
`config/registry.yaml`, no `canonical.py` alias, never predicted live. It is
deliberately modelled-but-not-registered because it cannot reach the gate's
sample floor before ~2032.

`docs/HOSTING.md` had already decided this. Its sizing table lists
`asian_handicap` (268k rows) in the **dropped** column, and the ~380 MB total
it arrives at depends on that. But the migration's printed backfill command
carries no market filter, so the archive load put every one of those rows
back — against a budget computed on the assumption they were gone.

**And the live-path trim had the same hole from the other side.**
`BB_STORE_UNMODELLED=0` is what makes the hosted tier viable at all —
570 MB/month down to 105 — and the workflow sets it. `ingest` honoured it;
`backfill` did not. The loop backfills the current season **on every tick**, so
on the hosted runner `asian_handicap` would have kept arriving forever through
the one writer the switch did not reach. A trim on the live board that the
archive quietly refills is not a trim.

Rule 3, third occurrence: **a fact written in one file is not enforced in
another** — here the file was `HOSTING.md` and the fact was a sizing decision.

`backfill` now honours the same switch with the same predicate, and the
archive's own values make the reuse exact rather than approximate: `h2h` is
stored at `point=None` and `totals` only ever at `2.5`, both modelled;
`asian_handicap` has no alias and fails. Measured, not assumed:

```
('h2h', None, 1391088)
('totals', 2.5, 199698)
```

**The refresh also exposed how the target had gone stale, which is a fact about
resuming rather than about markets.** Comparing 2019+ match counts per league,
source against target:

| league | src | tgt | gap |
|---|---|---|---|
| bundesliga | 2,151 | 1,530 | **621** |
| efl_champ | 3,900 | 3,888 | 12 |
| efl_league_one | 3,747 | 3,736 | 11 |
| efl_league_two | 3,788 | 3,776 | 12 |
| epl | 2,680 | 2,670 | 10 |
| la_liga | 2,690 | 2,680 | 10 |
| scottish_prem | 1,566 | 1,560 | 6 |

The 6-to-12 gaps are one matchday each — the seven leagues were loaded in an
earlier session and football happened since. The 621 is about two Bundesliga
seasons, and Bundesliga is the league whose 2026/27 file is still unpublished
(HTTP 300). **A partial archive on the target is silent**: it does not fail,
it trains on less.

### The free tier's runway is two weeks, and it was measured (2026-09-01)

The finished target sits at **398 MB of 500** — after a step that is worth
recording, because the obvious command does not do it. Dropping the 262,218
`asian_handicap` rows and reloading the archive left the database at **506 MB,
over the cap**, with `VACUUM` reporting zero dead tuples. The heap was fine;
the bloat was entirely in the indexes, and `VACUUM` never returns index space:

```
before   historical_odds_event_key_bookmaker_key_market_key_outcome__key   163 MB
         historical_odds_event_idx                                          19 MB
after    ...outcome__key                                                    66 MB
         historical_odds_event_idx                                           8 MB
```

`REINDEX` per index rather than `VACUUM FULL`, deliberately: a full rewrite
holds the old table while building the new one, which on a 500 MB tier at
506 MB is how you get a project locked read-only trying to save space.
Rebuilding one index at a time peaks at the size of the largest index.
**506 MB to 398 MB, no data touched.** `HOSTING.md` sized the move at
~380 MB, and the difference is the archive being nine leagues of h2h+totals
rather than the estimate. That is not the problem. The growth is.

`HOSTING.md` states ~105 MB/month for `odds_quotes` with the trim on. That
figure **checks out against the live loop**, which is worth recording because
it was an estimate when written:

```
consumed-market quotes written per full nine-league tick
  2026-09-01 04:00   11,534
  2026-08-30 15:00    9,552
  2026-08-29 11:00    8,455
  2026-08-28 07:00    8,817
```

~9,500 rows a tick x ~26 ticks a month = ~250,000 rows, and `odds_quotes` runs
about 0.42 KB a row, so **~105 MB/month**, exactly as predicted.

**What the sizing did not count is `raw_payloads`**, and the trim is the reason
it matters: `BB_STORE_UNMODELLED=0` is safe *because* the raw provider response
is still stored, so nothing is lost — which means the raw response is now
load-bearing rather than optional. Measured locally:

| day | payloads | compressed |
|---|---|---|
| 2026-09-01 | 27 | 1,928 kB |
| 2026-08-30 | 26 | 1,462 kB |
| 2026-08-29 | 26 | 2,015 kB |
| 2026-08-28 | 26 | 2,108 kB |

~2 MB per tick-day, ~**50 MB/month**. `pg_total_relation_size('raw_payloads')`
reports **24 kB** and is not wrong — the payloads are TOASTed out of line, so
the obvious query understates the table by three orders of magnitude. Anything
sizing this table by the obvious query will conclude it is free.

**~155 MB/month against 102 MB of headroom is about three weeks.** HOSTING.md's
"the default would spend the entire 500 MB inside a month" is right about the
default and, once the archive is in and payloads are counted, the trimmed
configuration buys weeks rather than months. This is a decision for the user —
retention on `odds_quotes` would be deleting from an append-only audit trail,
which Section 2 does not permit casually — and it is recorded here as measured
rather than fixed.

## 2026-12-02 — two defects found by reading production, eleven weeks in

First session since 10-11. Both found by querying Supabase read-only and
comparing the tick log's own numbers to what the ledger held.

### Settlement could only find a result under the prediction's own key

The tick log showed `efl_league_one` h2h at **62 OVERDUE (>7d, no result)**,
up from 56 a week earlier. Listing them by fixture made the cause obvious:
every Oxford United fixture since 09-19, plus a scatter of moved matches.

- **Alias.** Oxford came down into League One for 2026/27. The live board
  says "Oxford United" (`oxfordunited`), football-data says "Oxford"
  (`oxford`), and only League One's alias block lacked it. Every Oxford
  prediction keyed one way, every result the other. football-data also
  published "Oxford Utd" (11-04) and "Sheffield Utd" (E1) once each before
  correcting them; both rows persist and both are now aliased.
- **Date.** `build_event_key` embeds the UTC day, so a fixture that moves
  gets a new key. PSG v Lyon predicted for 10-25 was published under 10-26;
  Levante v Ath Bilbao predicted for 09-16 was played 10-21.

An alias fixes only rows written after it — predictions are append-only and
keep their key, which is rule 10 again ("changing what an event is called
changes it for every reader"), with settlement as the reader nobody updated.
`settle.resolve_elsewhere` now re-matches an unjoined prediction on its
canonical pairing: a result within 2 days is the same match; a LATER result
within 120 days is positive evidence the original fixture was not played, so
it voids (the docstring's rule — void needs positive evidence — holds; this
is evidence, not absence). Earlier results never count, so last season's
meeting is not read as this one.

Dry run on production with writes stubbed: League One 41 h2h + 29 totals
settle; La Liga 5 + 2 void; Bundesliga 2; Ligue 1 8. What stays overdue is
14 Nov — and football-data's own E2.csv has only 5 of that day's fixtures,
so those were postponed and are not yet replayed. Staying open is right.

### Phase B staked the same bet once per price move

`efl_champ` h2h entered Phase B on 2026-10-11. By 12-02: **276 stakes on
159 selections, 109 fixtures.** The idempotency key includes the price on
purpose — a moved line is a second observation — and `_log` staked every
observation. Blackburn v Wrexham Away was bet at 2.75, 2.78 and 2.63. The
original Phase 3 note warned "in Phase B the same defect debits the bankroll
for the same bet every tick"; the fix then covered an unchanged price only.

Now one stake per (event, outcome); later observations log at stake 0. It
doubled exposure without changing the verdict: first stake only, ROI
**−32.9%** (159 bets, per-bet CI [−43.7%, −0.1%] uncorrected). 50 of 109
fixtures also carry stakes on two outcomes — legitimate in paper mode, and
exactly what Section 13's correlated-exposure cap handles once armed.
