# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

**Phases 0-9 complete.** Phase 8's blockers are no longer named-but-open: the
model factory now takes a variable-line market, and Asian handicap was built,
backtested on nine leagues and deliberately **not registered** — see Phase 8.

**869 tests passing, 83% coverage, lint clean** (2026-08-28, fifth pass). Delivery item 10 (Telegram) is
**blocked at its access audit and needs the user** — no Telegram credentials
exist and only a human can supply them or say which groups were legitimately
joined. See "Next, in order".

**The Phase A observation loop is RUNNING as of 2026-08-25** — nine leagues,
every 28 hours, autopilot ON, supervised across reboots. Starting it found
three defects in the rate-limit guard, one of which would have burned a month
of the-odds-api's quota in three days and then reported RUNNING while the board
went dark. See Phase 10.

**It then went silent for 23 hours (2026-08-25 16:22 → 2026-08-26 15:28 UTC)
and nothing said so** — Docker was down, the retry loop was working perfectly,
and the heartbeat that would have reported it is a row in the database that was
down. `run-service.cmd` now starts the daemon itself. **The one standing
operating instruction is: leave Docker Desktop running.** See "The 23-hour
silence" under Phase 10 — it is the sixth thing a live run has found that no
test did, and the first found by reading a log.

**And `totals` had never been predicted once, on any league, since Phase 6
registered it** — the-odds-api was never asked for the market, so cloudbet's
single price sat below the three-book minimum and every totals fixture was
declined silently. One string in the connector. Fixed and verified live: **96
totals outcomes in one tick** where every prior tick logged zero. It cost the
cadence — the provider bills regions × markets, so the interval went 14h →
**28h**. See "The market that was registered, modelled, backtested — and never
fetched".

**And eight of the nine leagues were splitting every fixture across two event
keys** — `epl` was the only league with a `team_aliases` block. 65 fixtures, 65
book prices never reaching a consensus, plus a quieter mode where a live key the
archive never produces means a prediction can never settle at all. 135 aliases
applied, 38 left for a human because merging two clubs is silent and permanent.
See "Eight leagues were splitting every fixture in two".

**And Phase A could never have exited at all**, because nothing loaded the
current season's results: `settle` reads `match_results`, the archive stopped
at 2026-05-24, and every one of 303 predictions was open and would have stayed
open forever. `cycle` now refreshes the in-progress season before settling.
**First 20 settlements followed immediately** — 8 won, 12 lost, and 6 distinct
observations rather than 20 rows, which is the same day's counting fix proving
itself. See "Phase A could never have exited".

**Delivery item 11 (next sport) is audited and still blocked, but less so** —
basketball is the choice (NBA results are free back to 1990; NHL results are
paid), and no free historical *odds* source exists for either. The free unblock
is to accumulate the archive from live ingestion, and the loop that does the
accumulating is now running. See "Delivery item 11". Phase 5 (safeguards, buckets, tiers, explainability,
dashboard) and Phase 6 (always-on service, autopilot toggle, watchdog) are built
and exercised against live odds. The Phase A observation loop runs end to end;
the Section 19 market gate and the Section 10 model gate both exist and both
currently refuse to promote anything, which is them working.

**Phase 6's one live tick found three defects that 553 passing tests did not**,
including one shipping since Phase 2: `totals` was modelled and backtested on
all nine leagues and registered on none of them, so the live loop had never
predicted a single Over/Under outcome. Written up under Phase 6 below. The
pattern is now four for four — every phase that has been run against real odds
has found something no test did.

### Phase 1 — data layer (done, verified against live sources and a live DB)

- `models.py` — Section 3 normalized schema with Section 22 guards enforced at construction (decimal odds > 1.0, tz-aware UTC only, frozen). Plus `MatchResult` (label; `result` derived from the score so it cannot contradict it) and `HistoricalOdds` (archive prices, deliberately not `OddsQuote`).
- `registry.py` + `config/registry.yaml` — per-provider league keys, per-league **team aliases**, every market must declare `clv_measurable`.
- `sources/` — `OddsSource`/`StatsSource`/`NewsSource` interfaces, quota-aware `OddsSourcePool`, and five connectors:
  - **odds:** `cloudbet` (deep live markets), `the_odds_api` (cross-book consensus, 500/month), `odds_api_io` (100/hour, two recreational books)
  - **archive:** `football_data` (free historical prices and results, no key)
  - **news:** `api_football` (team news; free plan is 2022–2024 only and **10 requests/minute**, which the connector paces itself to rather than leaving to callers)
- `validation.py` — Section 4 trust layer. Governing rule: a failure to observe never collapses into an observation of nothing.
- `storage/` + `docker-compose.yml` — TimescaleDB, append-only by trigger, batched idempotent writes.
- `ingest.py` (live snapshot) and `backfill.py` (historical seasons).

Verified by execution: `decimal_odds <= 1.0` rejected by CHECK; UPDATE/DELETE on `odds_quotes` blocked by the append-only trigger (propagating correctly to hypertable *chunks*); live EPL ingest from both odds providers with raw payloads stored alongside normalized rows; 11 current EPL fixtures reconciling to one `event_key` from both providers (8 before the alias layer).

### Phase 2 — features and first model (done)

- `features.py` — point-in-time feature store. Elo, rolling form, rest days, de-vigged market probabilities, and **cross-book consensus/dispersion/outlier** features across the six books the archive carries. **No look-ahead by construction**: matches are walked in kickoff order and each row is written from state accumulated only from matches that had already finished, before that match's own result is applied.
- `backtest.py` — expanding-window walk-forward. Log loss + Brier + expected calibration error against the **de-vigged opening market** (not a uniform baseline), plus a flat-stake betting simulation at the best available price, which is what Section 19 actually grades.
- Two markets through one pipeline via `MarketDefinition` (Section 6 model-factory seed): match odds and Over/Under 2.5.
- **152 tests passing**, lint clean.

Training data: nine leagues (E0/E1/E2/E3/SC0/SP1/D1/I1/F1), 2005/06-2025/26 -
**77,274 matches, 1.85M priced outcomes**, up from 19,572 / 472k when only EPL
and the Championship were backfilled.

**Current honest result — no edge anywhere, so no bets.**

| league / market | model | market | gap | bets | ROI | 95% CI |
|---|---|---|---|---|---|---|
| serie_a h2h | 0.9578 | **0.9564** | +0.0014 | 4,905 | +3.52% | [-0.39%, +7.44%] |
| efl_league_one h2h | 1.0365 | **1.0324** | +0.0041 | 6,083 | -1.63% | [-5.23%, +1.97%] |
| scottish_prem h2h | 0.9652 | **0.9583** | +0.0069 | 2,908 | +2.37% | [-4.43%, +9.16%] |
| efl_champ h2h | 1.0450 | **1.0380** | +0.0070 | 6,707 | -1.83% | [-5.30%, +1.63%] |
| la_liga h2h | 0.9636 | **0.9562** | +0.0074 | 5,340 | +0.39% | [-4.60%, +5.38%] |
| efl_league_two h2h | 1.0624 | **1.0549** | +0.0075 | 6,288 | -1.13% | [-4.91%, +2.64%] |
| bundesliga h2h | 0.9887 | **0.9772** | +0.0115 | 4,104 | -1.56% | [-7.46%, +4.34%] |
| epl h2h | 0.9690 | **0.9556** | +0.0134 | 5,147 | -2.94% | [-7.88%, +1.99%] |
| ligue_1 h2h | 1.0048 | **0.9868** | +0.0180 | 4,687 | -4.65% | [-9.29%, -0.02%] |
| epl totals | 0.6841 | **0.6737** | +0.0104 | 1,574 | -3.96% | [-9.26%, +1.34%] |

**The market wins every single one.** Serie A is the closest the model has come
(+0.0014, essentially level) and its ROI interval still includes zero.

**Ligue 1's interval excludes zero — on the losing side — and that is the most
useful number in the table.** It is the multiple-comparisons problem arriving
on schedule: a 95% interval is a statement about ONE test, nine leagues times
two markets is ~18 tests, and about one of those clears a 95% bar on noise
alone. Here the accident landed on the wrong tail, which makes it obvious. Had
it landed on the right one it would have looked exactly like an edge, and
Section 19's gate as specified would have promoted it. **The gate must correct
for how many league/market combinations were searched before treating any
single interval as evidence.** `backtest --family-size N` now applies a Bonferroni
correction, and Ligue 1's interval becomes [-11.72%, +2.42%] under it — it
includes zero, as it always should have. Left uncorrected, the run prints a
warning naming the omission.

**Totals is now backtested on all nine leagues too, so the 18-combination
family is complete rather than assumed.** Every interval below is already
Bonferroni-corrected for those 18 (z=2.991):

| league totals | gap vs market | bets | ROI | 95% CI (corrected) |
|---|---|---|---|---|
| efl_champ | +0.0031 | 1,860 | -1.15% | [-8.52%, +6.21%] |
| efl_league_one | +0.0041 | 1,121 | -5.75% | [-14.78%, +3.29%] |
| efl_league_two | +0.0039 | 1,286 | -5.94% | [-14.37%, +2.48%] |
| ligue_1 | +0.0046 | 1,429 | +0.35% | [-8.03%, +8.73%] |
| bundesliga | +0.0086 | 1,212 | -1.07% | [-10.25%, +8.12%] |
| scottish_prem | +0.0090 | 806 | -8.72% | [-20.57%, +3.12%] |
| epl | +0.0104 | 1,574 | -3.96% | [-12.05%, +4.13%] |
| serie_a | +0.0107 | 1,709 | -6.18% | [-14.24%, +1.87%] |
| **la_liga** | **+0.0191** | 1,737 | **-8.38%** | **[-16.16%, -0.59%]** |

The market wins all nine again, and **La Liga totals excludes zero on the losing
side even after correction** — the only one of the eighteen that does. That is a
finding, not a null: the model reliably loses money on that combination. Worth
sitting next to the fact that La Liga h2h has the *strongest* CLV of any league
(+0.0650, 55.5%). Different markets on one league, so not a contradiction — but
a good reminder of why Section 19 gates per market *and* per league.


**What was tried, with numbers, so it is not re-derived:**

| change | effect |
|---|---|
| Gradient-boosted trees | Worse than logistic regression on the market price alone. Trees bin a strong continuous signal into thresholds and spend capacity on noisy form features. Recorded in `backtest._fit`. |
| Isotonic calibration on top | Measurably worse (0.9655 vs 0.9593). Logistic regression already optimizes log loss directly. Behind `--calibrate`. |
| Shot / shot-on-target / corner form | No help on either market, as ten columns or as four differentials. Reverted; numbers in `features.py`. |
| 4× more history (2005/06 onward) | Closed none of the gap on its own. |
| **Cross-book consensus + outlier** | **The one thing that worked.** Halved to thirded the gap on all three league/market combinations at once. |
| Opponent-adjusted form (result − Elo expectation over 5 matches) | Worse both as an addition (0.9746) and as a replacement for raw form (0.9745) vs 0.9739. Elo already carries opponent strength via `elo_diff`; this re-expresses it with five matches of noise attached. Recorded in `features.py`. |
| **Dropping every book-population feature** | **The second thing that worked, and it was found by running against live odds rather than by backtesting.** Improved all three combinations at once *and* removed a train/serve skew. See Phase 3 below. |
| **Team news (injuries/doubtfuls) as features** | **~Nothing over the closing price: +0.0002 log loss, weight 0.05 fitted on the test rows.** The reason is the finding: the line already moves with injuries between open and close (corr +0.1047, p=8.9e-11, n=3,818). Even a perfect injury-timing edge captures 0.48 probability points against a 1.09-point vig. Full numbers under "What team news is worth" in Phase 3. |
| **Rolling training window instead of expanding** | **Fixes the drift exactly where the drift is, and not much else.** La Liga totals is the largest single gain (0.6892 -> 0.6861 on a 10-year window) - it is the only league whose Over 2.5 rate FALLS across the archive (-2.2% first half to second, while every other league rises +0.3% to +8.6%), so an expanding window averages in stale high-scoring years the market has already repriced away. Across all 18: expanding wins 10, roll-10y wins 6, roll-5y wins 2, and every difference is 0.001-0.003. Forgetting five years costs more than staleness almost everywhere. A motivated challenger for the Section 10 gate, not a verdict - picking the best of three windows per combination is a 54-way search. |
| **Predicting the line's open→close drift instead of the match** | **Closed the avenue for the cost of one probe.** Walk-forward ridge on the same features, one row per (match, outcome), nine leagues: out-of-sample R² is ~0 and **six of nine are negative** — worse than predicting the mean. Best is la_liga at R²=0.0029 (corr 0.066), then serie_a 0.0021. Drift sd is ~0.022 everywhere, so there is variance to explain and these features do not explain it. Line movement is not more predictable than the match; it is *less*. |

Two bugs worth remembering, both found by measuring rather than by reading:
- The model was scored on every test row while the market was scored only on the rows it priced. The unpriced matches are systematically harder, so the "gap" measured which rows each side skipped.
- The ROI confidence interval was computed from aggregate return instead of per-bet profit, and reported EPL h2h as [−0.20%, −0.03%] — an interval excluding zero, exactly the condition Section 19 promotes on. Correctly computed it includes zero.

### Phase 3 — Phase A lifecycle and paper trading (in progress)

The observation loop runs end to end against live EPL odds, as one command:

```bash
uv run python -m better_bettor.cycle epl       # ingest -> predict -> settle, one turn
uv run python -m better_bettor.status epl      # phase, calibration, ROI, bankroll
uv run python -m better_bettor.clv epl         # closing-line value (Section 19 primary)
uv run python -m better_bettor.gate epl        # the Section 19 promotion gate, B <-> C
```

The three steps still exist separately (`ingest` / `predict` / `settle`) and
`cycle` composes them. A failed step does not stop the ones after it —
settlement reads results already stored, so a provider outage is no reason to
skip it — but a failed step is never summarised as one that found nothing, and
the exit code is non-zero only when something actually failed.

- `canonical.py` — live provider vocabularies (`soccer.match_odds/period=ft` +
  `home`; `h2h` + `Manchester City`) translated into the archive's
  (`h2h` + `Home`). Kept out of the connectors so a connector still records what
  a provider actually said. An unrecognised market or outcome returns None and
  is counted, never guessed.
- `predict.py` — trains on the full archive, reads the live board, logs **every
  outcome** with the price it could have been taken at. Logging only the picks
  would build the calibration curve on the sample where the model is most
  confident, and Phase A's exit is graded on calibration. Phase A stakes zero by
  construction, not by a flag.
- `settle.py` — three states. Void comes from the fixture's status, never from a
  missing score; an unpublished result stays open.
- `status.py` — hit rate, unit ROI and calibration kept apart (Section 18), each
  with its own denominator. `--advance` moves A → B and records why; it stops
  there, because B → C is the Section 19 gate.
- Ledger writes/reads in `storage/db.py`; `paper.calibration_error` alongside
  the criteria it feeds.

**The finding that matters, and it only appeared once real odds were involved.**
Twenty-two books priced Newcastle at home at 4.10; the model said 0.505. The
consensus *level* in the feature row was correct (0.252). What broke were the
features describing the book population around it:

| feature | archive (recent seasons) | live board |
|---|---|---|
| `books_priced` | 2 | 22 |
| `consensus_spread_*` | ~0.002 | ~0.008 |
| `best_price_overround` | +0.054 | −0.001 |
| `market_prob_*` | Pinnacle | absent — Pinnacle is not one of the 22 |

Those are now excluded from the model by default (`NON_TRANSFERABLE_PREFIXES`
in `backtest.py`) while remaining available to the market baseline. Doing so
**improved all three league/market combinations**, so it cost nothing. The same
live run now reads Newcastle 0.217 against a market of ~0.24.

Two guards came out of the same run: a fixture priced by fewer than three books
is not predicted on (its main input is missing, which is not the same as a
weaker prediction), and a quote from a market we do not model no longer counts
as a translation failure — Cloudbet ships hundreds of goalscorer and handicap
lines per fixture, and counting them reported ~400 failures per event.

**Closing-line value is now measured (`clv.py`), and it is the most useful
number the project has produced.** CLV is Section 19's primary criterion ahead
of ROI, because ROI on a few thousand bets is mostly variance while the line
moving toward a pick says the model saw something the market had not yet
priced. Measured like-for-like within one book — the edge against the benchmark
book's OWN opening price, not against the cross-book consensus, or the drift
would be the gap between two books rather than movement in one.

Nine leagues, walk-forward, Bonferroni-corrected for the 18 combinations
searched:

| league | corr | picks | mean drift | beat rate | 95% CI | vig/outcome |
|---|---|---|---|---|---|---|
| la_liga | +0.0650 | 4,640 | +0.00253 | 55.5% | **[+0.00147, +0.00359]** | 0.00857 |
| efl_league_one | +0.0374 | 5,121 | +0.00158 | 52.5% | **[+0.00055, +0.00262]** | 0.01171 |
| efl_champ | +0.0356 | 5,465 | +0.00112 | 52.2% | **[+0.00021, +0.00202]** | 0.00961 |
| bundesliga | +0.0258 | 3,231 | +0.00109 | 50.7% | [-0.00029, +0.00246] | 0.00830 |
| efl_league_two | +0.0210 | 5,084 | +0.00074 | 51.4% | [-0.00032, +0.00179] | 0.01193 |
| ligue_1 | +0.0095 | 3,748 | +0.00095 | 51.7% | [-0.00026, +0.00215] | 0.00901 |
| epl | +0.0068 | 4,119 | +0.00037 | 52.1% | [-0.00058, +0.00132] | 0.00810 |
| serie_a | +0.0039 | 4,376 | +0.00022 | 53.6% | [-0.00108, +0.00153] | 0.00850 |
| scottish_prem | -0.0057 | 2,407 | -0.00021 | 49.8% | [-0.00203, +0.00161] | 0.01051 |

**Three leagues clear the CLV bar and all three still lose money.** La Liga,
League One and the Championship have intervals excluding zero even after the
correction — the line really does move toward these picks, by 0.1 to 0.25
probability points, across a spread of 0.86 to 1.19. The signal is real and
four to eight times too small to pay for the ticket.

That reconciles the CLV table with the backtest table above, where the market
won all nine: the model is not blind, it knows a very small something, and it
does not know enough. It is also why `clv` measures `vig_per_outcome` on the
same picks the drift is measured on and prints it directly beneath — a gate
stopping at "the interval excludes zero" would have promoted all three.

**The decisive measurement: the model's disagreement with the market is worth
about nothing (`blend.py`).** The backtest asks whether the model beats the
market — no, on all eighteen. `blend` asks the sharper question: does the
model's *disagreement* carry any information? Blend `w * model + (1-w) * market`
and find the `w` that minimises log loss. A model that knows something the price
does not earns `w > 0` even where it loses head to head.

```
9 of 18 combinations give the model ZERO weight
best: serie_a h2h at w=0.45, gaining 0.0013 log loss
every other gain <= 0.0006
```

**And the weight is fitted ON the rows it is scored on**, deliberately — that
favours the model, so these are upper bounds; an out-of-sample weight could only
do worse. Serie A is also the combination that was closest in the backtest, and
it is the maximum of eighteen searches, which is where a maximum tends to land.

The diagnostic that led there, on the subset the simulator actually bets:

| | bets | model p | market p | observed |
|---|---|---|---|---|
| la_liga totals Over | 1,774 | 0.551 | **0.444** | **43.9%** |
| epl totals Over | 1,596 | 0.605 | **0.510** | **51.0%** |

The market's number is the observed frequency almost exactly. The model's is
8–11 points above it, on every side it bets, in both leagues. The selection rule
bets precisely where the model is most above the market, so the bets are a
sample of the model's largest positive errors — and the market being right
*in that sample* is the finding.

**What team news is worth: ~nothing, and for a reason worth knowing.** Measured
2026-08-23 on 53,813 API-FOOTBALL absences across 6,951 fixtures in six leagues
(Scottish Premiership and both lower EFL tiers return *no* injury data at all).

Graded against the **closing** price, never the opening one. Injury data is
keyed to the fixture and reflects team news at kickoff, so the closing line is
its contemporary; scoring it against an opening price from days earlier would
hand the model information the baseline could not have had, and that look-ahead
would look exactly like an edge. Test predictions pooled across leagues before
fitting one blend weight — per-league weights would be six tests on a few
hundred rows each, the exact trap Section 19 exists for.

```
POOLED, 2,304 test rows
  closing market log loss   0.9777
  best blend, base          w=0.00   0.9777   (gain +0.0000)
  best blend, base+news     w=0.05   0.9775   (gain +0.0002)
  what team news buys       +0.0002 log loss
```

**And here is why, which is the useful half.** The line itself moves with team
news, between open and close, in the right direction:

| measurement | value |
|---|---|
| corr(injury edge toward home, home open→close drift) | **+0.1047**, p = 8.9e-11, n = 3,818 |
| slope | **+0.00103** probability points of home drift per net player out |
| mean home drift when away is ≥3 players more depleted | +0.00480 (n = 704) |
| benchmark vig per outcome | **0.01094** |

The market prices injuries *before the close*. By the time a closing line
exists the information is inside it, so a model handed the same injury data
adds nothing to it. That is not a null result — it locates where the signal
went.

It also bounds what the avenue could ever have paid. Even a **perfect**
injury-timing edge — knowing about a three-player imbalance and betting the
opening line before it moved — captures 0.48 probability points against a
1.09-point spread. **Less than half the vig.** Same shape as the CLV finding,
now with a named mechanism: the signal is real, the market is faster, and the
margin is wider than the prize.

The remaining version of this idea is a *latency* race — reaching the news
before the market reprices — and this plan cannot run it: no live seasons, no
timestamp on the report itself, only on the fixture.

**Read the blend result precisely, because the model's own inputs matter here.** The
17 columns it actually receives are `consensus_prob_{home,draw,away}`, four Elo
columns, six form columns, two rest-days and two matches-played. So **the model
already has a price** — the cross-book consensus — and what it does *not* have
is the benchmark book's own `market_prob_*`, which is exactly what the baseline
is. The precise finding is therefore:

> A model given the cross-book consensus plus Elo, form and rest adds nothing to
> the benchmark book's price. Not that a model without price information failed —
> that everything *non-price* it carries is worth ~zero on top of a price.

**Two things this settles, and they should shape everything after it:**

1. **More features on the same public data will not close the gap.** Elo, form
   and rest days are the non-price half of the feature store, and the blend
   prices that half at approximately nothing. Section 8's "understanding layer"
   has to mean a signal the market has not already absorbed — not a better
   summary of one it has.
2. **Nothing will pass the Section 19 gate on this evidence, and that is the
   gate working.** Three leagues have statistically real CLV and fail on the
   vig; now the blend says even their disagreement is worth ≤0.05 weight.

**The Section 19 gate is built (`gate.py`), and it counts its own family size.**
That was the open item: `backtest --family-size N` is a number a human has to
remember, and the one run where it is forgotten is the run that promotes noise.
The gate takes it from the search *space* — every registered league times every
market the pipeline models, 18 today — rather than from a flag or from a log of
completed runs (a log has the same flaw more quietly: a search that was tried
and abandoned still made the survivor less surprising). Adding a tenth league
widens every existing interval, which is the correct direction.

Every criterion is a tri-state and the third state is the point: True passed,
False failed, **None could not be measured**. All three block promotion, but
None is not False — a failure means no edge, an absent measurement means the
gate does not yet know, and printing the second as the first sends someone
hunting for a problem in the model that is actually in the data. Section 19's
substitute bar for CLV-unmeasurable markets is stricter on every axis (1000
bets vs 400, 400 events vs 150, alpha 0.01 vs 0.05) and still passable, because
Section 6's micro-markets must not be stuck in Phase B forever. The gate runs
in **both directions** — a market that stops clearing it is demoted
automatically, because the alternative is a system whose most dangerous state
is the one state it cannot leave. Passing still places no bet: Section 2's
manual per-market arm step comes after.

**Two bugs the live loop found that 338 passing tests did not.** Both came from
running `cycle` against real odds and reading the output.

- **The idempotency key was indexed and inert.** `predictions` is a hypertable
  partitioned on `predicted_at`, and TimescaleDB requires the partitioning
  column in every unique index — so `UNIQUE (idempotency_key, predicted_at)`
  against a `now()` default can never collide. Four runs over an unchanged
  board wrote **15 rows for 9 distinct keys**. Phase A exits on 200 resolved
  predictions, so the bar would have been cleared by how often the loop ran
  rather than by how much was observed, and scheduling it more frequently would
  have promoted the system sooner. In Phase B the same defect debits the
  bankroll for the same bet every tick. Fixed with `WHERE NOT EXISTS`. The
  existing test passed `predicted_at=NOW` to both calls, exercising a
  constraint production never reaches, and stayed green throughout.
- **A Totals line we do not model counted as a translation failure** — 46 on
  one board, all Over/Under at 0.5/1.5/3.5/4.25. The rejection was correct;
  calling it a failure was not. Same shape as the ~400-per-event bug one level
  down: that one asked "is this a market we model?", this one forgot the LINE
  is part of that question.

**425 tests passing, lint clean.** The registry now carries nine leagues
(E0/E1/E2/E3/SC0/SP1/D1/I1/F1); every provider key was confirmed against the
live provider rather than recalled.


### Phase 4 — champion/challenger retrain loop (built, Section 10)

`champion.py` plus two append-only tables, `model_versions` and
`overfit_suspects`. Delivery-order item 4.

```bash
uv run python -m better_bettor.champion retrain la_liga --market totals --window 3800
uv run python -m better_bettor.champion retrain la_liga --market totals --window 3800 --apply
uv run python -m better_bettor.champion review
```

**Not to be confused with `gate.py`.** That is Section 19 and decides whether a
MARKET may move toward real money. This is Section 10 and decides which MODEL
drives picks. A market can be nowhere near promotion while its model is
retrained many times.

The gate is a **paired bootstrap** on per-row log-loss differences, and *paired*
is load-bearing: both models score the same matches, and match-to-match variance
dwarfs the difference between two models. Resampling unpaired, the interval
includes zero for every challenger forever — there is a test that demonstrates
exactly that, because it looks like a detail and silently disables the whole
mechanism. Validation is the most **recent** 20%, never a random split, which
would train on matches played after the ones it validates on.

**It refused its first challenger, and that is the useful part.** The window
sweep showed roll-10y beating expanding on La Liga totals (0.6892 → 0.6861),
which is what motivated the challenger. Properly tested against held-out recent
data:

```
challenger 0.6788 vs champion 0.6783 (worse by 0.0006)
95% CI [-0.0019, +0.0031] over 1,566 validation rows
QUARANTINED (attempt 1 of 3) - the challenger is worse
```

The sweep's "win" was an average across folds; on the data that actually
predicts the next match it does not hold, and it is inside the error bars
either way. **Eyeballing eighteen numbers and keeping the best is exactly what
Section 10 exists to prevent, and it caught me doing it.**

Quarantined, never discarded — the next retrain re-tries against a larger
window. Retirement takes three consecutive failures and is written to
`model_versions` as a decision, because a silent drop and a considered rejection
are indistinguishable afterwards. `champion review` reads sample size,
divergence and the interval, and says outright that whether a transfer window or
a rule change explains an entry is a human's call rather than labelling it.

### Phase 5 — safeguards, buckets, tiers, explainability, dashboard (done)

Delivery-order item 5, all five parts. Two of them (`buckets.py` Section 14 and
`confidence.py` Section 15) landed in earlier commits; the three below complete
it.

```bash
uv run python -m better_bettor.dashboard          # every registered market
uv run python -m better_bettor.dashboard epl      # one league
```

**`risk.py` — Section 13, and the dividing line the code was getting wrong.**
The protective stack turns on when real money is at stake, which means when a
market is **armed** (Section 20) — *not* when it reaches Phase C. A gate-cleared
market nobody has armed is still paper-trading. So paper-mode breakers are not
configured off, they are **structurally absent**: `assess` returns an empty
breaker tuple and `may_bet` is unconditionally True. The load-bearing test runs
**500 consecutive paper losses** with the bankroll wiped out several times over
through the real code path and asserts betting is still allowed — a config
default is something someone can change by accident, a missing code path is not.
The same 500 losses pause the same market once armed.

`Breaker.tripped` is a tri-state and **None blocks exactly as True does**, for
the opposite reason: True found a problem, None does not know whether there is
one. An unknown bankroll therefore pauses real-money betting rather than reading
as within limits. Voids neither break nor extend a losing streak, and the loss
windows are **net rather than gross** — ten losses and eleven wins in a window
has lost nothing, and a breaker counting only losses would pause a market that
was making money.

**`explain.py` — Section 16, and SHAP without the `shap` package.** Section 16
asks for SHAP-driven plain-English reasoning with zero required runtime LLM
dependency. It turns out the second requirement makes the first *cheaper*: the
model is a logistic regression behind a `StandardScaler`, and for a linear model
the SHAP value of feature j against a mean baseline is exactly
`coef[class,j] * (x_j - mean_j) / scale_j`. That is not an approximation of SHAP,
it **is** SHAP for this model class, in one multiply. A sampling explainer would
have been slower, dependent and less accurate at once.

The test proves it rather than asserting it: contributions plus intercept must
reproduce sklearn's own `decision_function` to 1e-9, for both the binary and
three-class fits. A feature at the training mean contributes exactly zero. A
non-linear pipeline **raises** instead of degrading — a quietly approximate
explanation is worse than none, because it reads identically.

Two things the phrasing refuses to do. It never converts a logit contribution
into probability points (the conversion is not linear, and a stated "+4%" would
be wrong undetectably). And an **imputed feature is labelled imputed** — `_fit`
adds a missingness indicator precisely so "no form history" stays distinct from
"form sits at the median", and the explanation is the exact point where a human
would otherwise read the median as measured. Templates carry a rising *and*
falling phrase per column, because low rest days is fixture congestion rather
than a negative amount of rest; a test asserts all 17 columns the model actually
receives have one, so a rename surfaces as a gap instead of a plausible sentence
about the wrong thing.

**`dashboard.py` — Section 18, and two panels that say they cannot be shown.**
Win rate and profitability are two panels with two denominators and no shared
row: the hit-rate panel contains no money, the unit panel contains no win
counts, both asserted. The unit panel carries Section 18's worked example
verbatim. The load-bearing test builds the disagreement both ways — 10 wins at
3.00 plus 10 losses is 50% and **+10 units**; 18 wins at 1.05 plus 2 losses is
**90%** and a loss — and the leaderboard ranks on money, so the worse hit rate
leads.

The module **composes** rather than recomputes: every panel is an existing
renderer, because a dashboard computing ROI its own way would eventually
disagree with the gate that promotes on it, and then the interesting question is
which one is lying. Absent stays distinct from zero throughout — a Phase A
market has a hit rate and no ROI and sorts *below* a losing Phase B market, since
letting None sort as zero would put every unstaked market on top and read as a
ranking it is not.

Section 17's behavioural panel **says blocked** rather than rendering plausible
placeholder patterns, and an empty calibration panel says "which is not
'perfectly calibrated'". The safeguard panel reads paper mode because nothing is
armed — a fact about the manual arm step never having been taken, not a default.

### Phase 6 — always-on service, autopilot toggle, watchdog (done)

Delivery-order item 6. `service.py` plus one append-only table, `autopilot_log`.

```bash
uv run python -m better_bettor.service status                  # the watchdog readout
uv run python -m better_bettor.service on --reason "..."       # Section 11 toggle
uv run python -m better_bettor.service run epl                 # the loop
uv run python -m better_bettor.service run epl --once          # one tick, then exit
uv run python -m better_bettor.service off --reason "..."
```

**The toggle starts a pipeline; it does not authorise a bet.** Real money still
needs Section 20's per-market arm step, and there is no code path from this
module to it — not a disabled one, an absent one. A toggle that has never been
flipped reads OFF, because a default-on autopilot would start itself.

**The watchdog reads two clocks and keeping them apart is the whole design.**
"Is the process alive" and "is work getting done" are different questions, and a
service paused by the toggle answers yes to the first and no to the second. One
clock renders that as a dead service — sending someone to restart a loop running
exactly as instructed — or renders a genuinely dead service as a deliberate
pause, which is worse, because it promises the loop will resume when the toggle
is flipped and nothing is there to notice. So **a paused loop still writes a
heartbeat tick with outcome `skipped`**, and silence means silence.

Five states, and the ones that look redundant are not: `NEVER_STARTED` is
distinct from `DEAD` (stale implies it used to run), and `FAILING` — alive,
ticking, nothing landing — is distinct from both. `PAUSED` counts as healthy;
reporting deliberate idleness as a fault is how an indicator gets ignored.

Ticks reuse `ingestion_runs` rather than adding a health table: it already
carries the tri-state outcome and is already what `last_successful_tick` reads.
A second health table would be a second answer to one question.

**The rate-limit guard is calibrated off the connectors, not assumed.** Cloudbet
and the-odds-api cost one request per league; odds-api.io fetches a listing plus
one `/odds` call per priced event, so its cost scales with the round. Costing
every provider uniformly puts nine leagues hourly at 27/hour and inside the free
plan — and the note further down this file records that exact configuration
overrunning it. Counted properly it is **117/hour and refused**, with the
refusal naming an interval that would fit. A guard that passes the case its own
documentation warns about is worse than no guard, because it is trusted.

Process-level restart stays with the supervisor or container runtime, as Section
22 says. What this owes them is a loop that does not die of a bad tick: 500
consecutive failing ticks and it is still going, tested.

Three of the five health states were verified against the live database
(`NEVER_STARTED` → `PAUSED` → `RUNNING`); `DEAD` and `FAILING` need time travel
and are covered by unit tests. **The toggle is currently OFF** — it was turned
on to verify a live tick and turned back off, because no scheduler is registered
and an ON toggle with nothing running would read DEAD within three hours.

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

### Phase 7 — gate metrics per market (done)

Delivery-order item 7: the four Section 19 metrics "computed **and visible** per
market". Computed was Phase 5's `gate.py`; visible was not — the report covered
one league and one market per invocation, and the dashboard had no gate panel.

- `gate <league>` covers every modelled market in the league now. `--market` is
  repeatable for one.
- `gate.summary_panel` gives one row per market — sample, ROI interval,
  drawdown, CLV, verdict — and **composes** `GateAssessment` rather than
  grading anything itself, so it cannot disagree with the gate that promotes.
- The dashboard carries it, for modelled markets only.

Four cell states, and the two that look alike are not: `+` met, `x` failed,
`?` **not measured**, `.` not checked at all. `?` blocks exactly as `x` does.
CLV is deliberately unmeasured on the dashboard — it retrains per market at ~a
minute each — and the panel says so, which also means **the dashboard verdict is
at most as permissive as the real gate, never more, by construction**.

### Phase 9 — live recommendations, and the number the ledger never stored

Delivery-order item 9's second half. The cross-sport leaderboard already
existed; the top-1-3 ranking appeared nowhere, though `confidence.py` had the
machinery from Phase 5. The dashboard now carries Section 15's two display
modes, rendered by `confidence.render` so a pick's tier on the panel is the tier
the handoff report gives it.

**Wiring it up exposed a hole in the ledger, and it is the interesting part.**
The panel needs what the MARKET thought per pick, and that was never stored.
Recovering it from the logged rows *looks* possible — `predict` logs every
outcome — and is wrong: `odds_at_prediction` is the **best price across books**,
so de-vigging one fixture's logged outcomes de-vigs a best-of-N book whose
overround is near zero. Verified rather than assumed: one live fixture's h2h
rows span 1xbet, betfair_ex_uk and smarkets. Every edge computed that way would
be inflated.

So `predictions` gained `market_probability` — the de-vigged cross-book
consensus, the same feature the model was compared against, written by `predict`
from the feature row it already had. **Verified live: model 0.562 vs market
0.514 on Fulham v Chelsea Away.**

Three details worth keeping:

- **Nullable, and NULL stays NULL.** Rows predating the column read as
  insufficient-data, and `assess` now says "none was recorded" rather than "the
  market did not price this outcome" — the second is a claim about the market,
  and only one of the two ways NULL arrives justifies it.
- **The bound is one constraint on both paths.** Written inline in `CREATE
  TABLE` it would apply only to fresh databases, leaving `schema.sql` describing
  two schemas that differ in what they refuse. It is `NOT VALID` deliberately:
  Postgres still enforces it on every INSERT, and skipping the retroactive scan
  keeps the file appliable to an append-only table that ever accepted a bad row.
- **One outcome seen on many ticks is one candidate, at the newest price.**
  Otherwise one fixture fills the top-3 with copies of itself at prices no
  longer on offer.

### Phase 8 — the micro-market catalog, audited rather than assumed

Delivery-order item 8 says to expand a connected sport's catalog "before
assuming this scales cleanly to every sport". `catalog.py` is that check, as a
repeatable command:

```bash
uv run python -m better_bettor.catalog epl            # last 6h of quotes
uv run python -m better_bettor.catalog epl --hours 24
```

**EPL, measured 2026-08-24: 57 distinct markets are already being quoted, and 5
are modelled.** Section 6's micro-market catalog is not missing from the data —
correct score, half-time/full-time, team totals, goal-interval and both-halves
markets are all ingested and stored on every tick. What is missing is the
ability to *use* them.

So the report grades what can be **validated**, not what is quoted, because
Section 8 allows walk-forward validation only. Five states, and the ones that
look alike are the point:

| state | meaning |
|---|---|
| MODELLED | translated, and the model factory has a definition |
| TRANSLATED | translated, no definition — work, not a blocker |
| NO_HISTORY | the archive was read and never carried it. Not fixable in code |
| ARCHIVE_UNKNOWN | the league has no archive rows at all, so nothing is known |
| UNTRANSLATED | the provider's name means nothing to us yet |

UNTRANSLATED is not NO_HISTORY: one says the archive lacks the past, the other
says we have not read the present, and only the second is one line of code.

**The actionable finding is Asian handicap.** EPL's archive holds **28,944 AH
rows**, Cloudbet quotes the market live (2,384 quotes in six hours), and
`canonical` has no alias for it — so a market the system could already be
modelling is invisible to it. It would never have shown up in a
what-is-quoted listing, because it is not being translated off the board.

**And it is not one more `MarketDefinition` entry, which is the item-8 answer.**
Two obstacles, both measured, both now recorded in `MarketDefinition`'s own
docstring — which is where the optimistic version of this claim was written:

1. **The line is per fixture, not per market.** `MarketDefinition.point` is one
   value for every match, which holds for Over/Under 2.5 and fails for a
   handicap. The archive carries **28 distinct AH lines from −3.75 to +3**.
   `point` would have to become a property of the row, and `label_for` take it
   as an argument rather than read it off `self`.
2. **52% of AH rows are quarter-lines** (−0.75, +1.25, …), which split the stake
   and settle in five states — win, half-win, push, half-loss, loss.
   `label_for` returns one label and `settlements.result` holds three. The money
   is already expressible (`settlements.returned` is an amount), but the
   training label and the hit-rate count are not.

**The model factory scales cleanly to fixed-line markets and does not, as
written, to variable-line ones.** That is the answer item 8 asked for, and it is
a better one than a rushed Asian handicap model with 52% of its labels wrong.

**Both obstacles are now removed for the half-line slice, and the market was
measured — see "Asian handicap, built and measured" below.** The short version:
it works, it is not worth running, and the reason is more interesting than the
result.

The in-play half of item 8 (event-driven triggers) is **not started and is
blocked upstream**: the archive carries only h2h, totals and asian_handicap, all
pre-match, so no in-play micro-market can be walk-forward validated at all. The
freshness-check half already exists — `db.latest_quote_rows` enforces an age
bound in SQL, so a book that stopped quoting cannot masquerade as a live price.

### Asian handicap, built and measured — and the reason not to run it

The two obstacles above are gone. `MarketDefinition` carries
`line_is_per_fixture`, `label_for` takes the line as an argument and **returns
None for a line it cannot label**, and `db.load_training_matches` resolves each
event's opening line and drops rows at any other one. `--market asian_handicap`
backtests today. Three things had to be right, all measured:

- **The line belongs to the fixture and the clock, not to the book.** Across
  25,334 archive handicap events, **zero** have two books quoting different
  lines at the same moment — so "the opening line" is well defined. It **moves**
  open→close on 8,795 of them (34.7%), and the archive stores the two as
  separate rows. Flattening by outcome name would let a close at −2.25 overwrite
  an open at −2, which is two different questions under one name.
- **An event whose line moved has no closing price here at all**, by
  construction. That is the honest reading: there was no closing price *for the
  market that opened*. It also means CLV is measurable on only the stable-line
  subset — 230 to 605 events per league.
- **The sign was verified, not reasoned about.** At line −0.5 the archive's
  cover rate equals the home-win rate to four decimals (0.4797 both, EPL), while
  the raw home-win rate swings 0.86 → 0.06 across lines and the cover rate stays
  flat near 0.5. A flipped sign would swing with it.

**Nine leagues, half opening lines only, Bonferroni-corrected for 27:**

| league | model | market | gap | bets | ROI | 95% CI (corrected) |
|---|---|---|---|---|---|---|
| efl_league_one | **0.6904** | 0.6959 | **−0.0055** | 289 | +11.17% | [−6.42%, +28.76%] |
| la_liga | **0.6880** | 0.6896 | **−0.0015** | 110 | −0.81% | [−30.43%, +28.81%] |
| serie_a | 0.6920 | 0.6903 | +0.0016 | 152 | +9.24% | [−15.71%, +34.19%] |
| epl | 0.6991 | 0.6950 | +0.0041 | 147 | +1.78% | [−23.26%, +26.82%] |
| efl_champ | 0.6967 | 0.6911 | +0.0056 | 208 | −7.22% | [−28.52%, +14.08%] |
| efl_league_two | 0.7051 | 0.6937 | +0.0115 | 305 | +3.30% | [−14.06%, +20.67%] |
| bundesliga | 0.7201 | 0.6937 | +0.0264 | 57 | +5.18% | [−34.94%, +45.29%] |
| ligue_1 | 0.7191 | 0.6911 | +0.0280 | 92 | −11.05% | [−42.06%, +19.96%] |
| scottish_prem | — | — | — | — | — | refused: 379 rows cannot support 5 folds |

**The model beats the market on two leagues — the first time in this project —
and it means nothing, for a reason that is the actual finding.**

`ln(2)` is **0.6931**. Every market number in that column sits within **0.0035**
of it, in both directions; on four of the eight leagues the de-vigged handicap
price is *worse* than a coin flip. **A handicap price carries essentially no
information, because the bookmaker's view is in the LINE, not the price.** For
1X2 the book says "Man City 1.20"; for a handicap it says "−1.5" and then prices
both sides at about even money. So "the model beat the market" here reads, in
full: *the model beat a coin flip by 0.0027 on 289 bets*. That is not the bar
this project has been failing to clear for eighteen combinations — it is a much
lower one, and clearing it is not evidence of anything.

**Which raises the obvious next idea, so it was screened before being built.**
If the price says nothing and the line says everything, feed the model the line.
The project's own screening test asks whether the candidate signal is already
priced, and whether what is left clears the vig:

| measurement | value |
|---|---|
| pooled home cover rate, all half lines | **0.4838** (n = 5,945) |
| deviation from a coin flip | −0.0162, **2.5σ** |
| direction | anti-home at every line, +0.5 exactly even |
| mean overround per handicap market (Pinnacle, open) | **0.02747** |
| **flat Away bet at every half line, best of two books** | **ROI +0.27%, SE 1.26%** |
| 95% CI, *uncorrected* | **[−2.20%, +2.74%]** |

So the bias in the line is real at 2.5σ and **worth +0.27% ± 1.26%** once a
price is attached — an interval that includes zero before any correction for the
five lines and nine leagues searched. Fourth attempt, fourth time the same
shape: **the signal is real, the price already has it, and the remainder is
inside the noise.** Do not add the line as a feature.

**And the market cannot be graded this decade even if it were interesting.**
The archive's handicap coverage starts in 2019, not 2005 — 62 to 111 half-line
events per league per year:

| | efl_league_two | epl | scottish_prem |
|---|---|---|---|
| half-line events / year | 111.3 | 81.8 | 47.4 |
| of which CLV-measurable (line stable) | 605 total | 399 total | 230 total |

Section 19 needs **400 settled bets** and 150 distinct events before it will look
at an ROI interval. At the backtest's observed rate of roughly two-thirds of a
bet per labelable event, the *fastest* league reaches 400 bets in about **five
and a half years** of live paper trading; the slowest never does. Scottish
Premiership cannot even be backtested — 379 rows against a 5-fold walk-forward,
and `walk_forward` **refuses rather than silently shrinking the window**, which
is the guard working.

**Decision: modelled, not registered.** `asian_handicap` is in `MARKETS` and
backtestable on demand; it is **not** in `config/registry.yaml`, has **no**
`canonical.py` alias, and the live loop does not predict it. Registering it
would spend a quota request per tick on a market that cannot reach the gate's
sample floor before ~2032.

**One cost was paid and paid correctly.** `gate.family_size_for` counts the
search space as `leagues × MARKETS`, so adding this market took the family from
18 to 27 and every existing interval widened with it — EPL h2h went from
[−7.88%, +1.99%] to [−10.78%, +4.89%]. That is not a side effect to route
around: nine more searches really were run, and the gate charging for them is
the entire reason it counts the space rather than a flag. The registry entry
would not have changed it either way, which is why "don't register it" is a
decision about quota and grading, not about the correction.

**What is left of the handicap archive, and what it would take.** The half-line
slice is 5,945 of 25,334 events. The other 19,389 — 17,553 quarter-line and
8,201 integer-line — need `settlements.result` to hold half-win, push and
half-loss, and the hit-rate panel to count a half-win as half. The money is
already expressible (`settlements.returned` is an amount); the label and the
count are not. Given the numbers above, that work buys access to a market whose
price is a coin flip. It is recorded here as understood, not as pending.

### Phase 10 — the loop is running, and starting it found three more defects

The first of the three standing blockers is cleared. Nine leagues, every 28
hours, autopilot ON, supervised across reboots:

```powershell
uv run python -m better_bettor.service status                     # RUNNING
```

`run-service.cmd` is the supervisor entry point and a Startup-folder VBS shim
launches it hidden at logon. **`schtasks /sc onlogon` was tried first and is
refused without elevation** — the snippet this file used to carry would not
have run as written. The Startup folder needs no privileges and gives the same
at-logon guarantee; process-level restart still belongs to a container runtime
if that is ever wanted, as Section 22 says.

**The pattern held: five for five.** Every phase run against real odds has
found something no test did, and this one found four — three in the rate-limit
guard Phase 6 was proud of, and one in the loop's own resilience. The first
three are the same mistake at a different scale: the guard models one thing and
the world enforces another.

1. **The watchdog condemned any loop slower than an hour.** `status` had no
   `--interval`, so its staleness bound was hardcoded at three *default* ticks
   = 3h. A healthy 14-hourly loop reads **DEAD** on every check. That is worse
   than a missing indicator: it sends someone to restart a loop that is running
   exactly as instructed, and after the second false alarm nobody reads it
   again. `status` now reports RUNNING against the configured cadence.

2. **A slower interval bought a bigger burst.** The guard budgeted an hourly
   *average* and odds-api.io enforces a *sliding window*. Nine leagues is 117
   requests fired back to back; at a 4-hour interval that averages 29/hour, so
   the guard passed it — and the provider still refuses at request 101. Phase
   6's own comment warns that "a guard that passes the case its documentation
   warns about is worse than no guard"; this was that, one level up. There is
   now a per-tick bar alongside the rate bar, and it names the league count
   that would fit.

3. **The guard had no concept of a monthly cap, and that is the one that
   mattered.** the-odds-api allows **500 requests per MONTH** — the registry
   has said so in a comment since Phase 1 — and the guard only ever knew
   requests per hour. Nine leagues four-hourly is 23/hour, inside any hourly
   bar, and **1,620/month against a cap of 500**. It would have run for three
   days and then gone quiet, leaving cloudbet's single book on the board. Below
   the three-book minimum `predict` enforces, so nothing would be predicted —
   while `service status` reported RUNNING, because ticks were still landing.
   **Silence that looks like health**, arriving on day four of an unattended
   loop.

   `PROVIDER_LIMITS` now carries each provider's own plan as (requests, window),
   and the windows differ by four orders of magnitude, which is the entire
   point. Probed rather than read off a pricing page: the-odds-api returns
   `x-requests-remaining` on every response and reported **480 of 500** on
   2026-08-25. A provider absent from the table has no cap we have *measured* —
   deliberately not the same as having none.

**What that cap actually costs, since it now sets the cadence.** 500/month over
nine leagues at 1 request each is 55 ticks a month — one every **13.1 hours**.
14 hours is the configured interval (463/month, with headroom). That is not a
choice about how fresh the board should be; it is the plan's ceiling.

It matters less than it looks: the idempotency fix means one outcome is logged
once however often the loop ticks, so Phase A's 200-resolved bar is not reached
faster by ticking more. What a slow cadence risks is *missing* a fixture, and a
14h tick gives every fixture about five looks inside `predict`'s 72h window.

**Superseded the next day, and the arithmetic above is why it moved.** Adding
`totals` to the-odds-api request doubled the per-league cost from 1 credit to 2
(it bills regions × markets), so the ceiling this paragraph describes went from
13.1 hours to 26, and the configured interval from 14h to **28h**. The
reasoning is unchanged and the numbers are not — see "The market that was
registered, modelled, backtested — and never fetched" below.

**odds-api.io was dropped from `odds_providers`, and it was measured, not
assumed.** Counted over every quote in the working database:

| provider | requests per league per tick | distinct books contributed |
|---|---|---|
| cloudbet | 1 | 1 |
| the_odds_api | 1 | **21** |
| **odds_api_io** | **11** | **2** (`1xbet`, `888Sport`) |

**85% of the quota cost for 2 books of 24.** Nine leagues through it is the 117
-request burst defect 2 refuses at any interval, so keeping it meant cutting to
seven leagues.

**That number was aggregated over the wrong axis, found 2026-08-26.** "2 books
of 24" is the h2h figure. Per market it reads differently: the-odds-api was
never asked for `totals` at all, so on that market odds-api.io was **2 books of
3** — and dropping it took totals below the consensus minimum and killed it
outright. The drop was still right, for the reason given; the measurement
behind it just could not see which market it was spending. Write-up under "The
market that was registered, modelled, backtested — and never fetched".

Two honest caveats against that trade, both recorded because they cut the other
way. First, `888Sport` (odds-api.io) sits beside the-odds-api's `sport888` on 23
of the same events under an unnormalised key — **suspected to be one operator
counted twice in the live consensus, and NOT confirmed**: the two keys have zero
co-observed selections in this snapshot, so the price comparison that would
settle it could not be run. If they are one book, odds-api.io's real marginal
contribution was *one*. Second, the registry's own comment says odds-api.io was
"what makes continuous polling affordable between the wider snapshots" — and
that is exactly what has been given up. Between the-odds-api's 14-hourly
snapshots only cloudbet's single book remains, below the three-book minimum, so
**the loop's useful cadence is now the-odds-api's cadence.** That is a
consequence of the 500/month cap, not of dropping the connector; the connector
is still built, tested and one registry line away from returning.

4. **And a fourth, which made "survives a reboot" false.** `serve` opened its
   database connection *outside* any try. Phase 6's claim that the loop takes
   500 consecutive failing ticks and keeps going is true of `tick`, per league —
   and that resilience lives **inside** a connection the loop could not open. An
   unreachable database killed it on the first tick, and that is exactly the
   state at logon: the supervisor starts the loop when the user signs in and the
   container runtime takes longer than that to come up. So the loop would have
   died at every reboot, in the one second it was supposed to be proving itself.

   It cannot even report the fact — the heartbeat is a row in the database that
   is down — so the watchdog reads DEAD, which is honest and unhelpful. The loop
   now retries. **Fast, at 60 seconds rather than the interval**, because the
   cause is usually a container seconds from ready and the alternative is
   sleeping fourteen hours through a thirty-second outage. It costs no quota:
   nothing was fetched.

   **Docker Desktop's own autostart was `false` on this machine, and the half-open
   gap that left closed itself around the loop for 23 hours before anyone looked
   — see "The 23-hour silence" below.** The fix is in `run-service.cmd` rather
   than in the Docker settings toggle: a machine setting does not survive a
   checkout, and the supervisor is already the repo's own entry point.

**First supervised tick, verified end to end.** Cost exactly the 9 the-odds-api
requests the guard predicted (480 -> 471, read from the response header before
and after). Eight of nine leagues logged **0 outcomes** — not a defect: it is a
Tuesday and they have no fixture inside `predict`'s 72h window. La Liga does,
and logged 12.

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

### Known issues — open

**Team aliases: one club left, and it is Elversberg.** Re-measured across all
nine leagues on 2026-08-27 after `reconcile` learned to count fixtures rather
than pairs — the figures this block used to carry (26 suffix mismatches, 12
split fixtures needing a canonical) are **stale and were an order of magnitude
too large**. What is actually outstanding:

| | |
|---|---|
| leagues with any unresolved club spelling | **1** (bundesliga) |
| splits the report *presented* as needing a human, 2026-08-27 | 4 — two were already merged, see 2026-08-28 |
| archive mismatches that match only at the END | **0** |
| clubs with no archive counterpart at all | **2** — `Elversberg` and `SV 07 Elversberg` |
| fixtures still splitting on the most recent tick | **2**, both theirs |
| book prices lost per tick | **2** |

**Re-confirmed 2026-08-28 with a working instrument, and it had stopped being
visible.** `reconcile` measured "the most recent tick" as the newest quote in
the WHOLE store, so a single `ingest epl --provider cloudbet` 12.8 hours
earlier pushed every other league's current keys outside the window and
`reconcile bundesliga` reported **all 16 of its splits as residue** - i.e.
that this entry had nothing left in it. Fixed (see "Seven more" above); the
figures in this table are the ones it now reports, and the other eight
leagues report zero.

**The 2026/27 Bundesliga file is still unpublished** - probed directly the
same day, HTTP 300, and `SeasonNotPublished` reports it as `not published
yet` rather than as a failure. So the unblock has not arrived and nothing is
guessed in the meantime, which is the intended behaviour rather than a
workaround.

**It is one club under two live spellings, and neither is in the archive**, so
no canonical can be derived — choosing one decides event identity for every row
after it. The bundesliga 2026/27 file is not published yet (HTTP 300, recorded
above), and the current-season backfill is what will produce a counterpart; the
right move is to wait for it rather than to guess ahead of it.

The cost of waiting is now measured rather than feared: **2 book prices a tick**
out of 20 on the affected fixtures, and predictions logged under the losing
spelling cannot settle. Nothing is guessed in the meantime, which is the
intended behaviour rather than a workaround.

**Stored events under superseded keys are not deleted.** Applying the aliases
made ~100 existing rows rebuild to a different key; `reconcile --quarantine`
archives them to JSON and then deletes, and that is **the user's call**, as the
duplicate Phase A rows below are. The live path already writes the merged key,
so this is residue, not an active defect.


**6 duplicate Phase A prediction rows in the working database** (15 rows, 9
distinct `idempotency_key`s), written by the four `cycle` runs that predated the
idempotency fix. They are zero-stake, so nothing financial is wrong, but they
inflate the Phase A resolved count by 6 of 200. **Left in place deliberately —
deleting rows from the audit trail is the user's call**, as the quarantine
decision was. The duplicates are identifiable by
`SELECT idempotency_key FROM predictions GROUP BY 1 HAVING count(*) > 1`, and
the fix means no new ones can appear.

### Known issues — all four resolved 2026-08-23

1. ~~Fabricated rows in the working database~~ and 2. ~~legacy event keys~~ and
   3. ~~duplicate event rows for one fixture~~ were the same problem: a stored
   `event_key` that no longer matches the key the fixture would be given today.
   `reconcile.py` finds them by rebuilding each key from the stored team names
   through the *current* alias map. Diagnosis first: the duplicates stopped
   receiving quotes on 2026-08-22, so the alias layer was already working and
   this was residue, not a live defect. **56 events and 5,783 quotes were
   archived to `quarantine/quarantine-20260823T132357Z.json` and then deleted**
   — recoverable from that file. Training data was untouched (19,572 -> 77,274
   match results, all from the archive tables). `reconcile epl` now reports
   "nothing to reconcile", including after a three-provider ingest.
4. ~~The unidentified 64-char key~~ is **odds-api.io**, established by probing
   (real key 200 on `/v3/events`, bogus key 401; rejected by six other
   candidates). Connector built and wired into `ingest`. Free plan: **100
   requests/hour**, at most **two bookmakers**, **recreational books only** —
   sharps and exchanges are 403.

### Phase 0/1 sport-selection audit (spec's revised Section 23 item 1)

The spec now requires sports be chosen by global betting popularity *narrowed
by real bettable odds coverage across more than one connected provider*, and
verified rather than assumed. Measured 2026-08-23 against the three live
providers:

| sport | on all 3 providers | cloudbet competitions | odds-api.io events |
|---|---|---|---|
| soccer | yes | **244** | n/a |
| ice hockey | yes | 18 | **7,693** |
| basketball | yes | 22 | **6,608** |
| american football | yes | 4 | 3,728 |
| baseball | yes | 8 | 2,036 |
| tennis | yes | 15 | 600 |
| **cricket** | yes | **24** | **330** |
| MMA | yes | 1 | n/a |

Two findings. First, multi-provider coverage does **not** discriminate — all
eight candidates are carried by all three providers, so the spec's coverage
filter passes everything and depth is what actually separates them. Second,
**cricket, which the spec names as the Phase 8 expansion target, has among the
thinnest coverage of the candidates** — 330 events against basketball's 6,608
and ice hockey's 7,693. On the spec's own rule that coverage beats popularity,
basketball or ice hockey would come before cricket.

Caveats, because this is one snapshot and the decision deserves them: it was
taken on a single August day, and sports have seasons — an out-of-season sport
is understated by a one-day count, which plausibly affects cricket and
American football here.

**The popularity half was attempted 2026-08-25, and the honest result is that it
cannot be completed from free sources — which still settles the decision.**

What is citable, from the vendors' own pages rather than from a search summary:

| source | figure | year |
|---|---|---|
| [IMARC](https://www.imarcgroup.com/sports-betting-market) | football **25.4%** of market share; total USD 111.9bn | 2025 |
| [Polaris](https://www.polarismarketresearch.com/industry-analysis/sports-betting-market) | football segment **30.0%** of revenue share | 2025 |

Three things follow, and the third is the one that matters:

1. **Football is the largest single sport globally**, on two independent
   vendors. So the project's existing choice of soccer is confirmed on *both*
   halves of the spec's rule, not just on coverage.
2. **Neither vendor publishes a per-sport breakdown below football.** Both name
   basketball, cricket, baseball, horse racing and hockey as segments and
   quantify none of them; the segmentation is the paywalled part. A secondary
   summary offered "basketball 16%, cricket 14%" and **neither number appears on
   either primary page**, so it is not recorded here as a figure.
3. **The two sources disagree by 4.6 points on the one number they both give.**
   That bounds how much any single vendor figure is worth, and it means a
   cricket-vs-basketball ordering taken from one of them would be inside the
   disagreement between them.

There is also a methodological caveat that survives even if the breakdown were
obtained: a market-research *revenue* share is operator revenue weighted by
geography and margin, which is not the same quantity as betting popularity or
bet count. The spec asks for popularity; the available sources sell revenue.

**Consequence for the next-sport decision: coverage is the only half that can
discriminate, and it already does.** Cricket's 330 events against ice hockey's
7,693 and basketball's 6,608 is a 20x gap; nothing in the popularity evidence is
precise enough to overturn a 20x gap, and the spec's own rule puts coverage
first anyway. So the ordering stands as measured — **basketball or ice hockey
before cricket** — and it now stands as a decision rather than as half an audit.

**Which of the two is now settled, and not by coverage.** Delivery item 11's own
access audit found NHL *results* behind a paid plan while NBA results are free
back to 1990 — and coverage depth cannot beat having no labels to train on. So
the next sport is **basketball**, for a reason this audit could not have seen,
because it measured odds coverage and the binding constraint was results.

### Delivery item 11 — the next sport, audited before anything is built

Section 23 requires the resource audit before a phase that adds a dependency,
and this one changes the answer the Phase 0/1 audit reached on coverage alone.
Probed 2026-08-25, never read off a pricing page.

| capability | basketball (NBA) | ice hockey (NHL) |
|---|---|---|
| live bettable odds, 3 providers | yes — 6,608 events | yes — **7,693 events** |
| historical **results** (the label) | **yes — free, back to 1990** | **no — 401, paid plan** |
| historical **odds** | no — 401, paid plan | no — 401, paid plan |

**Ice hockey has the deepest live odds coverage and no free results at all, so
basketball is the next sport — and the reason is the labels, not the odds.**
`balldontlie` returns 200 for NBA games in 1990, 2022, 2023 and 2024 with full
box scores, and **401 for NHL games**: "requires a Paid or Paid+ subscription".
Only NHL *teams* is free, which is a lookup table, not training data. Without
labels there is nothing to train at all, which outranks the 16% live-coverage
gap that put hockey first on coverage — a gap the Phase 0/1 audit already
flagged as within its own one-day-snapshot seasonality caveat.

**Historical odds do not exist free for either sport, and three candidates were
eliminated by probing:**

- `balldontlie` `/v1/odds` → **401 Unauthorized**.
- the-odds-api `/v4/historical/...` → **401**,
  `HISTORICAL_UNAVAILABLE_ON_FREE_USAGE_PLAN`, verbatim. (Quota untouched:
  480/500 remaining.)
- **sportsbookreviewsonline.com** — the archive every search result still points
  at for free NBA/NHL opening and closing lines — **returns 404 on the domain
  root**. Not frozen, as the summaries claim: gone. This is the clearest case
  yet for this project's rule of probing rather than reading; a plan built on
  that source would have failed at the first download.

**What the missing odds actually cost, which is the point.** It is not one weak
feature. Everything this project grades on needs a historical price:

- the **market baseline** — the entire standard the model is measured against.
  Without it a backtest can only compare to uniform, and this file argues at
  length that beating uniform is not the bar.
- **CLV** — Section 19's *primary* criterion, which needs an opening and a
  closing price for the same selection.
- the **de-vigged consensus feature** — which Phase 2 measured as the one thing
  that ever worked, and Phase 3 as effectively the model's whole edge.

So a basketball connector could be written today and **nothing it produced could
be validated**. It would ship a model with no yardstick, which is the failure
mode Section 8's walk-forward-only rule exists to prevent.

**Two unblocks, and one of them is free.**

1. **Buy the history.** the-odds-api's paid tier restores `/v4/historical`. A
   price check belongs in the same audit as the decision to spend, and has not
   been done.
2. **Build it forward, which this system is already shaped for.** `odds_quotes`
   is append-only and stores raw plus normalized rows at every tick, so
   registering basketball and ingesting live odds *accumulates the archive that
   cannot be bought* — with an advantage the purchased one would not have: it is
   recorded at the same fidelity the live board is read at, so the train/serve
   skew Phase 3 found in the book-population features cannot arise. The registry
   is config-driven precisely so this is three steps and no core rewrite
   (Section 5).

**Route 2 is the recommendation, and it is blocked behind the loop, not behind
money.** It needs `service run` actually running, which is the user's outstanding
call, and it costs provider quota per tick on top of the nine soccer leagues the
existing guard already refuses to run hourly. It also needs patience: an NBA
season's game count was **not measured** — the free tier returned **429 on the
second rapid page request**, so the pagination count was abandoned rather than
hammered, and no figure is recorded here in place of one.

**Not started, deliberately.** A connector whose output cannot be walk-forward
validated is exactly what Section 23 item 0 exists to catch before it is written.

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

### Three standing decisions, taken by the user 2026-08-28

All three were put to the user with the numbers above. **All three are
deferrals, and none of them is an omission** — recorded here because a decision
not to act is invisible afterwards unless it is written down, which is the same
reason `champion retrain` logs a refusal.

| decision | choice | why |
|---|---|---|
| **Item 10, Telegram** | **skip for now** | Needs api_id/api_hash, an interactive Telethon login and a list of legitimately-joined groups. Nothing is built against it, deliberately — a credibility scorer with no messages to score would compute the fabricated number Section 2 forbids. |
| **Item 11, basketball** | **wait until October** | The NBA season has not started, so there is nothing to fetch and nothing to accumulate before then. Costs nothing and decides nothing prematurely. By October a full month of soccer data will also say whether the Phase A projection is holding. |
| **The 161 superseded keys** | **leave them** | Zero were written to in the most recent tick, and the figures re-measured identically on 08-27 and 08-28. Inert residue does not get more expensive by being deferred, and the reporting noise it caused has now been fixed at the reporting layer instead. |

**What that leaves as the whole of the remaining work:** keep the loop running,
and keep reading its output. Items 10, 11 and 12 are deferred or gated; every
public-data signal candidate is screened and negative; the Section 19 gate
refuses all eighteen markets and is right to. **The project is complete up to
the two things it cannot do without either money or a Telegram login, and the
next real event is Phase A's first exit, projected early October 2026.**

**When basketball is revisited in October, three things are already known and
should not be re-derived:** the choice is basketball over ice hockey because NBA
*results* are free back to 1990 and NHL results are paid; no free historical
*odds* exist for either, so the only route is accumulating forward from live
ingestion; and the quota to pay for it has to come from somewhere — the named
candidate is `scottish_prem`, which has the worst CLV of the nine, is slowest to
Phase A, and could not be backtested on Asian handicap at all.

### Next, in order

**State of play as of 2026-08-27: the loop is RUNNING and its h2h board is
whole again.** Nine leagues, every **28 hours**, under a Startup-folder
supervisor that starts Docker itself. The two remaining blockers are still the
user's. See "Phase 10" for what starting it cost and what it found.

**What 2026-08-27 changed. Eight defects, every one found by reading output,
and the first is the largest regression this project has produced.** Six of
them came from one later pass over `service status`, `dashboard` and a single
`predict --explain`, and are written up under "Five defects found by reading
the dashboard and the watchdog" above. In one line each:

- **The watchdog could not have reported a dead loop for 84 hours.** The two
  clocks Phase 6 built collapsed into one when the cadence reached 28h, because
  `serve` slept the whole interval in a single call and wrote nothing between
  ticks. The 23-hour silence of 2026-08-25 would still be invisible. Hourly
  heartbeat, and each clock now graded against its own bound.
- **The calibration curve was still counting rows** - n=22 against a hit-rate
  panel reporting 8 on the same screen. The row-versus-observation fix landed
  in two places on 2026-08-26 and stopped one panel short, and this is the
  panel that file called "the worse half".
- **A calibration error from two observations was printed as a failed
  criterion** (`0.429 > 0.05`), which is None reported as False.
- **Two different quantities were both called "edge", both with a `%`** - the
  dashboard's +18.8 probability POINTS beside `predict`'s +43.1% return, on one
  pick, in the panel a human reads before sizing a bet.
- **Section 16 named two views of one rating in opposite clauses of one
  sentence** - `elo_expectation_home` is a monotone transform of `elo_diff`
  (corr 0.993), so 92.3% of their combined push cancels and both got named.
- **Six years out of the division was being read as six years of rest.** Pulling
  on the previous line's real driver found `rest_days_away = 2254` on a board
  where every other club read 105. 501 rows in nine leagues are absences rather
  than rest, and they raise the pooled sd from **13.66 to 94.84** - so
  `StandardScaler` was shrinking every ordinary fixture's rest signal to a
  seventh of its scale. INSUFFICIENT above 150 days, not a cap. The board's
  top-ranked edge fell 12.1 probability points.

**And the day's sharper rule:** four of those five were a fact the codebase had
already written down in a comment, and an output that did not honour it. *A
comment is not a guard, and this codebase's comments are good enough to be
mistaken for one.*

The two found earlier in the day:

- **Yesterday's alias fix cost 73% of the h2h board.** Merging the event keys
  rewrote the EVENT's team names and not the QUOTE's outcome names, so
  the-odds-api's 20 books stopped translating on 79 of 130 fixtures and every
  one of those fell to cloudbet's single price and was declined. h2h outcomes
  per tick went **192 -> 51**, with **la_liga, bundesliga and efl_league_two
  logging zero** while the tick reported success. Fixed, and **147 observations
  recovered from stored quotes at zero quota cost**.
  **The alias work was verified by counting books on the key - which is what
  changed - rather than predictions produced, which is what mattered.**
- **A restart inside the cadence spent a full tick.** `serve` ticked
  unconditionally at startup and the supervisor starts it at every logon, so
  the quota guard's divisor was never enforced: **eleven starts in two days,
  quota 470 -> 319** against a budget of ~31 for that span. Gated on
  `last_successful_tick`; `--once` still always ticks. Verified live - the
  restart that picked up both fixes cost 0 credits.

- **The recommendation panel offered one fixture under several identities.**
  Six of the top ten were duplicates, and the stale copy carried the *larger*
  edge. Same root as the first: `picks_from_open` keyed on the stored
  `event_key`, which stopped being one-per-fixture when the aliases landed.
- **The fixture-to-prediction conversion is 99% on h2h, not 68%.** The old
  number divided 66 real conversions by 160 event keys, 93 of which are
  superseded residue. Every weeks-to-Phase-B row shortens by about a third -
  first decision early October 2026, last early January 2027.

- **Section 16 explained every negative-coefficient feature backwards.** One
  sign picked both the clause ("because" vs "despite") and which of the
  template's two phrases to use, and the templates describe the FEATURE. A
  Barcelona home fixture at 1.28 was explained as "the cross-book consensus
  leaning to a draw".
- **Thirteen clubs were named in the registry by their slug**, so the feature
  store found no history for them: 6,731 team-matches invisible, and event keys
  slug both sides so every identity check passed. Found by making the tick
  line name its note kinds instead of counting them.

**Three modules keyed on an identity the alias layer had changed under them**
(`canonical`, `picks_from_open`, and the conversion denominator), which is
worth stating as a rule: *changing what an event is called changes it for every
reader, and the readers are in different files.* Same family as the
registry/translator/fetcher rule from 2026-08-26.

**And the shape now has two halves.** A component correct about a question
slightly different from the one being asked - and, new today, *a verification
measuring the thing that changed rather than the thing that mattered*.

**What 2026-08-26 changed. Nine defects, all found by running something and
reading the output, against a suite that was green for every one of them:**

- The loop **went silent for 23 hours** on its second day and nothing reported
  it. `run-service.cmd` now starts the Docker daemon. **Operating instruction:
  leave Docker Desktop running.**
- **`totals` had never produced a prediction on any league** — the-odds-api was
  never asked for the market. Fixed; 96 outcomes in the first tick after.
  Cost the cadence: 14h → 28h, because the provider bills regions × markets.
- **`catalog` could not have found that**, because it graded translation and
  history and not book count. It counts books now, and nothing else is dead.
- **Phase A counted rows rather than observations**, so its 200 bar was partly
  a function of tick frequency. Caught before the first settlement, so no
  published number moves.
- **Phase A's exit is now projected from measured fixture rates**: mid-October
  2026 for the fastest league/market, ~March 2027 for the slowest, as a
  pessimistic bound. That is the answer to "when does this produce anything".

- **Phase A could never have exited**: nothing loaded the current season's
  results, so all 303 predictions were unsettleable. `cycle` now backfills the
  in-progress season before settling. **First 20 settlements followed
  immediately** — 8 won, 12 lost, 6 distinct observations.
- **An unpublished season parsed as an empty one** — HTTP 300 with an HTML body
  slipped under a `>= 400` guard. Would have silently undone the fix above for
  Bundesliga.
- **Eight leagues split every fixture across two event keys.** 135 aliases
  applied, 38 decisions left for a human.
- **Section 16 had no caller at all**, and wiring it up is what found the alias
  defect.

**The one thing worth re-measuring rather than re-deriving: one uninterrupted
week of ticking.** It settles the fixture-to-prediction conversion rate, which
is the widest error bar in the Phase A projection, and it is the first week the
loop has had a real chance at.

**The rule the day produced, stated once because it recurred three times:** *a
guard that is described but not invoked is indistinguishable from a guard that
found nothing.* `totals` was registered and never fetched; `explain` was built
and never called; `unresolved_team_names` was a sentence in a docstring. This
codebase writes good enough docstrings that the description reads like evidence.

**And the second rule, which recurred four times:** every one of these was a
component being correct about a question slightly different from the one being
asked of it. `settle` truthfully reported "no published result yet" about a
database nobody was filling. `reconcile` truthfully reported that every key
rebuilt to itself. `catalog` truthfully reported that `totals` was modelled.
None of them was wrong; all of them were answering next to the point.

| blocked on | what it gates | what unblocks it |
|---|---|---|
| ~~the loop not running~~ | — | **done 2026-08-25, see Phase 10** |
| **no Telegram credentials** | delivery item 10 | api_id/api_hash + an interactive login + which groups are legitimately joined |
| **no free historical odds outside soccer** | delivery item 11 | buy it, or keep the loop running and accumulate it — now actually possible |

Section 17 (betting splits) stays blocked with no connected source, and item 12
(real money) is gated behind 1-11 by the spec. **All six public-data signal
candidates are now screened and all six are negative**, so there is no research
item left that does not need one of the two remaining unblocks.

- ~~Start the loop~~ **running since 2026-08-25.** Toggle ON, nine leagues,
  28h, supervised by `run-service.cmd` launched from a Startup-folder VBS shim.
  `service status` reads RUNNING with no arguments.
  **`--interval` is no longer needed and should not be passed** — the cadence
  is `service.CONFIGURED_INTERVAL_SECONDS` and every reader defaults to it.
  Phase 10's instruction to remember the flag was a deferral, not a fix, and
  `dashboard` shipped without it and reported this loop three hours stale; see
  "Two defects the dashboard showed".
  **And leave Docker Desktop running** — the supervisor starts the daemon at
  logon now, but nothing restarts it if it is quit from the tray mid-session,
  and the loop then stalls silently until the next logon.
- ~~Asian handicap~~ **done, and the answer is "modelled, not registered".**
  The half-line slice is built, tested and backtested on nine leagues; the
  numbers and the decision are under "Asian handicap, built and measured"
  above. The one-line version: a handicap PRICE is a coin flip by construction
  (every market log loss within 0.0035 of ln(2)), so beating it is not the bar
  — and the LINE's real 2.5σ bias is worth +0.27% ± 1.26% once a price is
  attached. The quarter- and integer-line remainder still needs fractional
  settlement states; it is recorded as understood rather than pending, because
  it buys access to a market whose price says nothing.
- **Find a signal the market has not already absorbed.** **Six** independent
  attempts have now failed in the same direction, which is itself the strongest
  result the project has — and every unblocked public-data candidate is now
  screened:

  | attempt | verdict |
  |---|---|
  | Elo/form/rest on top of the price (`blend`) | 9 of 18 combinations give the model **zero** weight; best gain 0.0013 |
  | Line movement as a training target | out-of-sample R² ~0, **negative in six of nine** |
  | Team news (53,813 absences) | +0.0002 log loss — **because the line already moves with injuries**, corr +0.105, p=8.9e-11 |
  | The Asian handicap line's own bias | real at **2.5σ** (cover 0.4838, n=5,945) and worth **+0.27% ± 1.26%** once priced |
  | Promoted/relegated handling | the suspected weakness is **not there** — model is relatively *best* on low-experience rows |
  | Per-book bias | sharpest-to-dullest spread is **0.0026** against a 0.008-0.012 vig |

  These are six different kinds of public information — features, a
  market-structure bias, a suspected weakness that turned out not to exist, and
  the differences between the books themselves — and not one of them is worth
  the spread. Assume the next public-data candidate
  will score the same and demand evidence before spending on it.

  **The screening test, which is cheap and should come first every time:** ask
  whether the *line already moves with the candidate signal* (the injury/drift
  correlation above is the template), and whether the movement clears the vig.
  If the line moves, the market has it; if the movement is smaller than the
  spread, even winning the race loses money. Only then is a `blend` run worth
  the compute.

  What is left, ranked:
  1. **Telegram tips (Section 7)** — non-price information by construction, and
     the only remaining candidate with a plausible route to something the market
     has not seen. Also the one with the most Section 2 constraints attached
     (only groups already legitimately joined; exclude, never down-weight, any
     source suspected of inside information).

     **Delivery item 10, and its Section 23 access audit was run 2026-08-25:
     BLOCKED, and it needs the user.** `.env` carries sixteen keys and **none of
     them is Telegram** — no `TELEGRAM_API_ID`, no `TELEGRAM_API_HASH`, no
     session string. Two things are needed and only the user can supply either:

     - **API credentials** from my.telegram.org (api_id + api_hash), plus a
       first interactive login, which Telethon requires a human for.
     - **Which groups are already legitimately joined.** Section 2 permits only
       those, and it is not a question the code can answer — an account's
       membership list says what was joined, not what was joined legitimately.

     Nothing is built against this yet **on purpose**. A `SignalSource` plus a
     credibility scorer with no messages to score is scaffolding, and a
     credibility score computed from zero observations is precisely the
     fabricated number Section 2 forbids. The audit result is the deliverable
     here, as item 0 intends.
  2. **Betting splits (Section 17)** — blocked, no connected source exposes
     them. Still flagged pending rather than faked.
  3. **A latency race on team news** — reaching the news before the market
     reprices. The measurement above bounds the prize at under half the vig at
     the benchmark book, so it is only interesting at best-of-N pricing, and it
     needs a plan with live seasons and a timestamp on the *report* rather than
     on the fixture.
  4. ~~Promoted/relegated handling~~ **screened 2026-08-25, and the suspected
     weakness is not there.** Features are built per league, so a promoted team
     enters at `ELO_START` with no history and converges at K=20 — slowly. If
     that hurt, the model's deficit to the market would be largest on rows where
     a team has little league experience. Segmenting the held-out block by
     `min(matches_played_home, matches_played_away)`, pooled over all nine
     leagues, 13,037 priced test rows:

     | league experience | n | model | market | gap |
     |---|---|---|---|---|
     | 0-20 matches | 299 | 1.0204 | 1.0208 | **−0.0003** |
     | 20-38 matches | 325 | 1.0047 | 1.0061 | **−0.0014** |
     | 38-76 matches | 676 | 0.9908 | 0.9875 | +0.0033 |
     | 76-152 matches | 1,437 | 1.0041 | 0.9965 | +0.0076 |
     | 152+ matches | 10,300 | 0.9973 | 0.9945 | +0.0028 |

     **The model is at its relatively *best* on exactly the rows the hypothesis
     said it would be worst on**, and slightly worse everywhere else. The likely
     reason is the one this file keeps arriving at: with little history the
     non-price features are mostly imputed, so the model leans on the consensus
     price — and leaning on the price is where it performs best relative to the
     market. The blend result already said its non-price half is worth ~zero.

     Worth recording how this nearly went the other way: **on EPL alone the
     20-38 band showed the model beating the market by 0.0113 — on n=59.**
     Pooled to n=325 it is −0.0014. A promoted-team fix built on the first
     number would have been built on nothing.

  5. ~~Per-book bias~~ **screened 2026-08-25, and there is nothing to bet.**
     De-vigged opening h2h log loss per book, on the **41,973 matches every one
     of the six archive books priced in full** — like for like, so no book is
     flattered by skipping hard fixtures:

     | book | log loss | vs best |
     |---|---|---|
     | **pinnacle** | **0.9989** | — |
     | vcbet | 0.9994 | +0.0004 |
     | bet365 | 0.9995 | +0.0006 |
     | bwin | 1.0003 | +0.0014 |
     | williamhill | 1.0004 | +0.0015 |
     | interwetten | 1.0015 | +0.0026 |
     | six-book CONSENSUS | 0.9996 | +0.0007 |

     **The entire spread from sharpest book to dullest is 0.0026**, against a vig
     of ~0.008–0.012 per outcome. Books really do differ, consistently and in a
     stable order — and perfectly exploiting the dullest one is three to five
     times inside the spread. Fifth candidate, fifth time the same shape.

     Two by-products worth keeping. **`BENCHMARK_BOOK = "pinnacle"` is now
     measured rather than asserted** — features.py called it "the sharpest line
     in this archive" and it is, by 0.0004. And **the six-book consensus is
     *worse* than Pinnacle alone** (0.9996 vs 0.9989); `consensus_prob_*` is used
     regardless because Pinnacle is not on the live board at all (Phase 3), so
     the consensus is what survives the trip to production. **That substitution
     costs 0.0007 log loss** — about 5% of the model's 0.0134 gap to the market
     on EPL h2h, so it is not the explanation for the gap.
  6. ~~Closing-line consensus as a training target~~ and ~~team news~~: closed,
     numbers above.
- ~~La Liga totals is worth one look~~ **looked at, and diagnosed. The features
  are wrong for it, the reason is structural, and the fix still does not clear
  Section 10.** Two measurements did it.

  **First: 70% of the totals training rows have no price at all.** The archive's
  match results start in 2005; its *odds* do not. h2h prices begin in 2012 and
  totals and asian_handicap in 2019, so of 77,274 matches only 49,108 (64%) carry
  an h2h price and 23,115 (30%) a totals one. sklearn says so out loud and it had
  never been read: `Skipping features without any observed values: [0 1]` on the
  first fold, where indices 0 and 1 are `consensus_prob_over/under` — **that
  fold's model is trained with no price information whatsoever**, on 4,848 rows
  that all predate the totals archive.

  **`backtest` now says both of these itself**, because sklearn said the first
  one to stderr under a stack trace on every run and it went unread for weeks:

  ```
  3 fold(s) dropped - no priced rows in the block, so there was no market to
  compare against. The table above is 2 fold(s), not the number requested.

  trained WITHOUT these columns (no observed value anywhere in the training window):
    consensus_prob_over              1 of 2 fold(s)
    consensus_prob_under             1 of 2 fold(s)
    An absent column is not a weak one. The numbers below come from a model
    that never saw it.
  ```

  The dropped-fold line is the other half of the same defect and was found while
  looking for the first: `--folds 5` on La Liga totals silently produced **two**,
  because three blocks predate the totals archive entirely and were skipped.
  `walk_forward` already refuses to shrink the training *window* silently; it was
  shrinking the fold *count* silently.

  **All 18 combinations were then re-run under the new reporting, and the result
  corrects a headline number in this file.** The pattern is perfectly uniform:

  | | folds shown | dropped | columns absent |
  |---|---|---|---|
  | h2h, all nine leagues | **4** | 1 | none |
  | totals, all nine leagues | **2** | 3 | `consensus_prob_over/under`, in **1 of the 2** |

  So every h2h number in this file is a 4-fold result, not the 5 the default
  implies — the numbers stand, the fold count was misstated. **Every totals
  number is a 2-fold result of which one fold was trained with no price column
  at all**, and that is not cosmetic. Split the two folds apart:

  | league totals | blind fold gap | **priced fold gap** |
  |---|---|---|
  | efl_champ | +0.0068 | **+0.0000** |
  | efl_league_one | +0.0087 | **+0.0003** |
  | efl_league_two | +0.0079 | **+0.0004** |
  | bundesliga | +0.0164 | **+0.0012** |
  | ligue_1 | +0.0085 | **+0.0019** |
  | scottish_prem | +0.0123 | +0.0058 |
  | epl | +0.0146 | +0.0068 |
  | serie_a | +0.0106 | +0.0110 |
  | la_liga | +0.0276 | **+0.0114** |

  **Once the model actually has its price column it is level with the market on
  five of nine totals leagues** — +0.0000 to +0.0019 — where the published table
  above reports +0.0031 to +0.0191. The larger published gaps are substantially
  an artefact of averaging in a fold whose model could not see a price.

  **Read that as a diagnostic and not as a new headline, for two reasons.** The
  priced fold is ONE fold — a single train/test split, not a walk-forward — and
  choosing it after seeing both is a selection. And level is not ahead: nothing
  here is an edge, and none of the ROI, CLV or gate numbers move. What it does
  change is the *interpretation*: "the market wins totals by 0.003 to 0.019" was
  reading a training-data gap as a modelling gap.

  **No flag was added for it**, deliberately. A `--start-at-the-priced-era`
  option is one more axis to search, and Section 10's gate already refused the
  priced-era window as a challenger on the one league where it looked strongest.

  **Second: La Liga is the only league where the base rate moved the wrong way.**
  Over 2.5 rate, pre-2019 vs the priced era:

  | league | pre-2019 | 2019 on | shift |
  |---|---|---|---|
  | **la_liga** | 0.5054 | **0.4688** | **−0.0366** |
  | efl_champ | 0.4793 | 0.4721 | −0.0072 |
  | efl_league_two | 0.4736 | 0.4667 | −0.0069 |
  | efl_league_one | 0.4849 | 0.4908 | +0.0059 |
  | scottish_prem | 0.4979 | 0.5218 | +0.0239 |
  | serie_a | 0.4867 | 0.5225 | +0.0357 |
  | epl | 0.5089 | 0.5479 | +0.0389 |
  | bundesliga | 0.5485 | 0.6144 | +0.0658 |
  | ligue_1 | 0.4386 | 0.5236 | +0.0851 |

  Put together: the model learns "Over ≈ 50.5%" from 5,109 La Liga matches with
  **no price feature to anchor it**, then predicts an era where Over hits 46.9%.
  That is precisely the observed symptom — model 0.551 on Over, market 0.444,
  truth 43.9% — and it is not that the book's line is unusually sharp.

  **The fix was tested through Section 10 rather than eyeballed, and refused.**
  `champion retrain la_liga --market totals --window 2800` (roughly the priced
  era) scored **0.6760 against the champion's 0.6783** — better by 0.0023, and
  better than the roll-10y challenger's 0.6788, so it is the best variant tried.
  95% CI **[−0.0049, +0.0006]** over 1,566 validation rows: quarantined, attempt
  1 of 3. Second time the gate has refused a La Liga totals challenger (both now on the overfit log, see "The audit trail had one of the two refusals"), and both
  times the challenger was motivated by a mechanism that is now confirmed in the
  data. **A confirmed mechanism is not a confirmed improvement**, and 1,566
  validation rows cannot resolve 0.0023.

  **The general lesson is worth more than the league.** Every window experiment
  in this file is partly a *priced-era* experiment and does not look like one:
  "expanding vs rolling" and "trained on rows that have a price vs rows that do
  not" are confounded, because the price era is the recent era by construction.
  Read the roll-10y sweep with that in mind.
- ~~Backfill the two markets across the seven new leagues~~ **done** — totals is
  backtested on all nine, so the 18-combination family is measured rather than
  assumed. Table above.
- ~~Finish the Phase 0/1 audit's popularity half~~ **attempted, and it cannot be
  finished from free sources — but the decision no longer needs it.** Two
  vendors publish football's share (25.4% and 30.0% for 2025) and neither
  publishes the breakdown below it; they disagree by 4.6 points on the one
  figure they share. Soccer is confirmed as the right current sport on both
  halves. For the *next* sport, coverage is the only half that discriminates and
  the gap is 20x, so **basketball** (item 11's audit picks it over ice hockey,
  whose results are paid) **before cricket** stands as a
  decision. Numbers and caveats under the Phase 0/1 audit above.
- **Section 17 behavioral analysis stays pending**: it needs a source carrying
  betting splits (bet-count % vs money % per side). None of the three connected
  odds providers exposes them. The spec is explicit that this is flagged as
  pending rather than faked with placeholder data.
- API-FOOTBALL connector as the first `StatsSource`/`NewsSource`. **Access
  audited 2026-08-23 by probing, not by reading the pricing page** (Section 23
  requires the audit before a phase that adds a dependency):

  | check | result |
  |---|---|
  | `/status` | 200, plan **Free**, active to 2027-08-22, **100 requests/day** |
  | `/leagues?id=39` | seasons 2019–2026 are *listed* |
  | `/injuries?league=39&season=2023` | **3,853 records** |
  | `/injuries?league=39&season=2025` | **0 — "Free plans do not have access to this season, try from 2022 to 2024"** |
  | `/injuries?league=39&season=2026` | same refusal |

  **The season list lies about what the plan can fetch**, which is exactly why
  this was probed. The consequence is decisive for how the connector is used:
  **it cannot carry a live team-news signal at all.** Live Phase A/B fixtures
  are 2025/26 and the plan refuses those seasons.

  That does *not* make it useless, because the question it would answer is
  historical anyway: **does team news add anything over the market price?** Test
  it on 2022–2024 with `blend`. If the weight is zero there, the avenue closes
  and no paid plan is worth buying. If it is not zero, the finding justifies the
  upgrade — which is the right order to spend money in.

  One trap to design around when that experiment happens: `/injuries` is keyed
  to a fixture and reflects team news *at kickoff*. The archive's
  `market_prob_*` is an **opening** price, often days earlier. Joining them
  naively gives the model information the opening price could not have had — a
  look-ahead against the baseline rather than against the outcome, which is
  subtler than the usual kind and would look like a genuine edge.

Gotcha: `docker compose` fails from the Bash tool (`docker-credential-desktop` not on the MSYS PATH). **Use the PowerShell tool for docker commands.**

## Commands

```bash
uv sync                        # install (creates .venv, pins Python >=3.13)
uv run pytest                  # full test suite (DB tests skip if the container is down)
uv run pytest tests/test_odds.py::test_devig_of_a_fair_market_is_a_noop   # single test
uv run ruff check .            # lint

uv run python -m better_bettor.ingest epl              # one live snapshot -> DB
uv run python -m better_bettor.backfill epl 2223 2324  # historical seasons -> DB
uv run python -m better_bettor.backtest epl            # walk-forward, match odds
uv run python -m better_bettor.backtest epl --market totals
uv run python -m better_bettor.backtest epl --market asian_handicap  # half lines only

uv run python -m better_bettor.cycle epl               # one Phase A turn (ingest+predict+settle)
uv run python -m better_bettor.clv epl --family-size 18 # closing-line value
uv run python -m better_bettor.gate epl                # Section 19 gate, report only
uv run python -m better_bettor.gate epl --apply        # ...and record the promotion/demotion
uv run python -m better_bettor.blend --all             # how much weight the model deserves
uv run python -m better_bettor.champion retrain epl --window 3800   # Section 10 model gate
uv run python -m better_bettor.champion review          # analyse the overfit-suspect log
uv run python -m better_bettor.buckets epl              # Section 14 odds-bucket table
uv run python -m better_bettor.dashboard                # Section 18, every market

uv run python -m better_bettor.service status                  # watchdog readout
uv run python -m better_bettor.service on --reason "…"  # Section 11 autopilot toggle
uv run python -m better_bettor.service run                     # the running config
uv run python -m better_bettor.service run epl --once   # one tick, then exit
# Do NOT pass --interval. The cadence is service.CONFIGURED_INTERVAL_SECONDS
# and every health reader defaults to it; the flag exists for one-offs only.

uv run python -m better_bettor.gate epl                 # now covers EVERY modelled market
uv run python -m better_bettor.catalog epl              # Section 6 catalog: what can be validated
```

Docker (PowerShell, not Bash — see gotcha above):

```powershell
docker compose up -d
docker exec betterbettor-db psql -U betterbettor -d betterbettor -c "\dt"
```

Note: `python` is not on PATH on this machine — use `py` or `uv run python`.

## What this is

A self-improving sports prediction and paper-trading research system: ingest live odds/stats/news (and eventually Telegram tips), engineer features, train and continually retrain per-market calibrated models, simulate bets against real live odds, and only promote a market to real-money execution after it clears a statistical edge gate — which even then stays behind a manual per-market "arm" step.

**`betting_ml_system_prompt.md` is the full spec and source of truth.** It is long (23 sections) — read the relevant section before implementing rather than working from memory of it. Section numbers below refer to that file.

## Hard constraints (non-negotiable — Section 2)

These override convenience or "just make it work" shortcuts at every phase:

- Paper-trading only until the Section 19 promotion gate passes. No real-money order ever submits before that.
- Even post-gate, real-money execution requires an explicit, logged, per-market manual "arm" step — never auto-start from a metric crossing a threshold.
- Real-money execution only against a bookmaker with an official, documented API for programmatic bet placement. Never scrape/reverse-engineer a bookmaker's own UI.
- Never automate on suspected inside/manipulated-outcome information — exclude the source entirely, don't just down-weight it.
- Respect every API's/Telegram's rate limits and ToS; only join Telegram groups already legitimately joined.
- Everything is logged with an immutable audit trail (predictions, simulated bets, real trades, model versions, retrain events, quarantined updates).
- No silent assumptions: insufficient data must be reported as "insufficient data," never guessed, interpolated, or proxied without explicit approval first.

## Architecture (as specified — not yet built)

- **Data layer (Section 3):** pluggable one-adapter-per-source connectors implementing `OddsSource` / `StatsSource` / `NewsSource` interfaces, normalized into a common schema, odds standardized to decimal at ingestion. Raw + normalized time-series stored append-only for honest point-in-time backtesting (no look-ahead leakage).
- **Validation/trust layer (Section 4):** allowlisted scraping only (via Scrapling), structural sanity checks, corroboration required before "confirmed," explicit scrape-failure state (never treated as "no change"), outlier gate on prediction shifts, dedicated data-validation-suspect log.
- **Extensibility (Section 5):** sport/league registry (config, not hardcoded) drives which connectors feed which sport; adding a sport is a 3-step no-core-rewrite process.
- **Market taxonomy (Section 6):** full per-sport market catalog (not just headline moneyline/spread/totals), event-driven inference for in-play micro-markets, model-factory pattern (generic pipeline parameterized by market definition, not one hand-built model per market).
- **Signal aggregation (Section 7):** `SignalSource` for Telegram tip channels, credibility-scored per channel, excluded (not down-weighted) if based on inside information.
- **Modeling (Sections 8-10):** per-market calibrated models (isotonic/Platt), proper scoring rules (log loss/Brier, not raw accuracy), walk-forward validation only, champion/challenger promotion gate with an overfit-suspect quarantine log.
- **Lifecycle (Section 11):** Phase A (observation-only, zero bets, shadow predictions) → Phase B (active paper-betting) → Phase C (gate-cleared, handoff-ready but still paper until armed) — gated per market/league, not globally.
- **Paper-trading engine (Section 12):** one continuous bankroll per market/strategy across model versions, fractional-Kelly staking ramped in gradually, void/cancelled outcomes handled as a distinct settlement state.
- **Risk safeguards (Section 13):** paper mode optimizes for uninterrupted learning (no loss-limit pauses); real-money mode gets the full protective stack (loss limits, consecutive-loss pause, correlated-exposure caps per event).
- **Promotion gate (Section 19):** CLV where measurable (else a stricter substitute bar), unit-based ROI with a confidence interval excluding zero, minimum correlation-aware sample size, drawdown checks — gated per market/league, and re-checked continuously (demotion is automatic if a market stops qualifying).
- **Behavioral analysis (Section 17 — new, and nothing is built yet):** population-level study of *why bettors in general* behave as they do, mined from betting-splits data (bet-count % vs money % per side) and paired with cited behavioural-science research — loss-chasing/break-even effect, gambler's fallacy, variable-ratio reinforcement, near-miss, illusion of control, sunk cost — plus an honest structural + behavioural account of the house edge. Explicitly **never** about the user's own bets, never a bet trigger, never a safeguard input, never marketing. **Blocked until a source carrying betting splits is connected**, and the spec says to flag it as pending rather than fake it with placeholder data.
- **Explainability (Section 16) & dashboard (Section 18):** every pick gets a plain-language, template-based reasoning (SHAP-driven; no required LLM dependency) and a calibration-earned confidence tier; dashboard separates raw hit-rate from unit-based P&L and shows phase/gate/safeguard status per market.
- **Real-money execution (Section 20):** single `ExecutionAdapter` interface, one concrete implementation against a bookmaker's official API, recommend-only by default.
- **Suggested stack (Section 21):** Python (pandas/polars, scikit-learn + LightGBM/XGBoost), Postgres/TimescaleDB, an event-stream layer alongside polling, Telethon/Pyrogram, Scrapling, Docker per-service. Explicitly a recommendation, not a requirement. **No required runtime dependency on any LLM/AI API** — the two optional LLM upgrade points (tip parsing, pick explanations) must default to non-AI implementations.

## Delivery order (Section 23)

Build and check in after each phase — don't build silently across many phases at once:

0. Resource/access audit (API keys, installs, credentials needed) — re-run before each later phase that adds a new dependency, not front-loaded.
1. Data layer + registry + first 3-4 connectors (start with football) + validation layer + hardening basics (secrets, sanity bounds, idempotency, UTC) from day one.
2. Feature store + first calibrated model + walk-forward backtest, headline markets only.
3. Phase A/B lifecycle + paper-trading engine wired to live odds.
4. Champion/challenger retrain loop + overfit-suspect log/review command.
5. Risk safeguards + odds-bucket analysis + confidence tiering + explainability + dashboard.
6. Always-on background service + autopilot toggle + watchdog.
7. Promotion-gate metrics per market.
8. Expand one connected sport (e.g. cricket) to its full in-play micro-market catalog.
9. Cross-sport leaderboard + top-1-3 ranking.
10. Telegram signal ingestion + credibility scoring.
11. First additional-sport connector added end-to-end.
12. Real-money execution adapter, recommend-only, only after 1-11 are working and reviewed.
13. Test coverage lands alongside each phase above, not as a separate final step.

## Session continuity (Section 23)

This build spans many sessions. Commit small and often. Keep this file's "Project status" and phase-progress notes current *during* the session (what's done, what's in-progress and its exact state, open questions for the user, known issues) so a new session can resume from this file plus the repo state without re-explanation.

**Pushing is paused (set 2026-08-22, by the user).** Do **not** run `git push`. Commits accumulate locally as a backlog and the user pushes them in batches, roughly one per day, to spread the history out over time. This overrides Section 23's "push every few commits": that guidance assumed the remote was the resume point, so while pushing is paused the *local* repo plus this file is the resume point instead — and the machine is a single point of failure until the backlog is pushed.

At the end of a session, report the backlog instead of pushing it:

```bash
git rev-list --count origin/master..HEAD    # how many are waiting
git log --oneline origin/master..HEAD       # what they are
```

Baseline: everything up to and including `246a53c` is already on the remote
(confirmed against `origin/master` on 2026-08-23, not recalled).
