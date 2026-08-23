# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

**Phases 0-2 complete. Phase 3 in progress — the Phase A observation loop runs end to end against live odds.**

### Phase 1 — data layer (done, verified against live sources and a live DB)

- `models.py` — Section 3 normalized schema with Section 22 guards enforced at construction (decimal odds > 1.0, tz-aware UTC only, frozen). Plus `MatchResult` (label; `result` derived from the score so it cannot contradict it) and `HistoricalOdds` (archive prices, deliberately not `OddsQuote`).
- `registry.py` + `config/registry.yaml` — per-provider league keys, per-league **team aliases**, every market must declare `clv_measurable`.
- `sources/` — `OddsSource`/`StatsSource`/`NewsSource` interfaces, quota-aware `OddsSourcePool`, and three connectors: `cloudbet` (deep live markets), `the_odds_api` (cross-book consensus, 500/month), `football_data` (free historical archive, no key).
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

Two bugs worth remembering, both found by measuring rather than by reading:
- The model was scored on every test row while the market was scored only on the rows it priced. The unpriced matches are systematically harder, so the "gap" measured which rows each side skipped.
- The ROI confidence interval was computed from aggregate return instead of per-bet profit, and reported EPL h2h as [−0.20%, −0.03%] — an interval excluding zero, exactly the condition Section 19 promotes on. Correctly computed it includes zero.

### Phase 3 — Phase A lifecycle and paper trading (in progress)

The observation loop runs end to end against live EPL odds:

```bash
uv run python -m better_bettor.ingest epl      # live board -> odds_quotes
uv run python -m better_bettor.predict epl     # -> predictions (Phase A: stake 0)
uv run python -m better_bettor.settle epl      # -> settlements + bankroll ledger
uv run python -m better_bettor.status epl      # phase, calibration, ROI, bankroll
```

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

**245 tests passing, lint clean.** The registry now carries nine leagues
(E0/E1/E2/E3/SC0/SP1/D1/I1/F1); every provider key was confirmed against the
live provider rather than recalled.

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
American football here. And the *popularity* half of the check is **not done**:
the spec asks for current figures to be verified rather than assumed, and no
citable source for global betting volume has been consulted. That half is an
open item, not a completed one, and the ordering above is coverage only.

### Next, in order

- **Wire the multiple-comparisons correction into the Section 19 gate itself.**
  `paper.corrected_z(family_size)` (Bonferroni, chosen over Sidak because these
  tests are correlated) and `backtest --family-size N` exist and are tested:
  Ligue 1's [-9.29%, -0.02%] becomes [-11.72%, +2.42%] once corrected for the
  18 combinations actually searched. What remains is making the *gate* pass its
  own family size rather than leaving it as a flag a human must remember.
- **Run the Phase A loop on a schedule.** `ingest` -> `predict` -> `settle` is
  three manual commands. Phase A needs 14 days and 200 resolved predictions
  before `status --advance` moves anything, and that clock only runs if the
  loop does. odds-api.io's 100/hour now makes continuous polling affordable.
- Backfill the two markets across the seven new leagues (only h2h has been
  backtested on them; `totals` is one flag per league).
- Finish the Phase 0/1 audit's popularity half against a citable source, then
  decide the next sport on both halves rather than one.
- More signal: closing-line consensus as a *training target* rather than a
  feature (predicting where the line moves is a different and easier problem
  than predicting the match), promoted/relegated team handling, per-book bias.
- **Section 17 behavioral analysis stays pending**: it needs a source carrying
  betting splits (bet-count % vs money % per side). None of the three connected
  odds providers exposes them. The spec is explicit that this is flagged as
  pending rather than faked with placeholder data.
- API-FOOTBALL connector as the first `StatsSource`/`NewsSource` (free tier: seasons 2022–2024, 100 req/day — Phase 2 training context, not live Phase A/B).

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

Baseline: everything up to and including `61dc916` is already on the remote.
