# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

**Phases 0 and 1 complete. Phase 2 complete — feature store, first calibrated model and walk-forward backtest are running on real data for two markets.**

### Phase 1 — data layer (done, verified against live sources and a live DB)

- `models.py` — Section 3 normalized schema with Section 21 guards enforced at construction (decimal odds > 1.0, tz-aware UTC only, frozen). Plus `MatchResult` (label; `result` derived from the score so it cannot contradict it) and `HistoricalOdds` (archive prices, deliberately not `OddsQuote`).
- `registry.py` + `config/registry.yaml` — per-provider league keys, per-league **team aliases**, every market must declare `clv_measurable`.
- `sources/` — `OddsSource`/`StatsSource`/`NewsSource` interfaces, quota-aware `OddsSourcePool`, and three connectors: `cloudbet` (deep live markets), `the_odds_api` (cross-book consensus, 500/month), `football_data` (free historical archive, no key).
- `validation.py` — Section 4 trust layer. Governing rule: a failure to observe never collapses into an observation of nothing.
- `storage/` + `docker-compose.yml` — TimescaleDB, append-only by trigger, batched idempotent writes.
- `ingest.py` (live snapshot) and `backfill.py` (historical seasons).

Verified by execution: `decimal_odds <= 1.0` rejected by CHECK; UPDATE/DELETE on `odds_quotes` blocked by the append-only trigger (propagating correctly to hypertable *chunks*); live EPL ingest from both odds providers with raw payloads stored alongside normalized rows; 11 current EPL fixtures reconciling to one `event_key` from both providers (8 before the alias layer).

### Phase 2 — features and first model (done)

- `features.py` — point-in-time feature store. Elo, rolling form, rest days, de-vigged market probabilities, and **cross-book consensus/dispersion/outlier** features across the six books the archive carries. **No look-ahead by construction**: matches are walked in kickoff order and each row is written from state accumulated only from matches that had already finished, before that match's own result is applied.
- `backtest.py` — expanding-window walk-forward. Log loss + Brier + expected calibration error against the **de-vigged opening market** (not a uniform baseline), plus a flat-stake betting simulation at the best available price, which is what Section 18 actually grades.
- Two markets through one pipeline via `MarketDefinition` (Section 6 model-factory seed): match odds and Over/Under 2.5.
- **152 tests passing**, lint clean.

Training data: EPL 2005/06–2025/26 and Championship 2005/06–2025/26 — 19,572 matches, 472k priced outcomes.

**Current honest result — no edge anywhere, so no bets.**

| league / market | model | market | gap | bets | ROI | 95% CI |
|---|---|---|---|---|---|---|
| EPL h2h | 0.9739 | **0.9556** | +0.0183 | 5,901 | −0.12% | [−4.91%, +4.68%] |
| EPL totals | 0.6866 | **0.6737** | +0.0130 | 1,744 | −5.07% | [−10.30%, +0.16%] |
| Championship h2h | 1.0501 | **1.0380** | +0.0115 | 7,948 | −2.69% | [−6.07%, +0.69%] |

Every interval includes zero. Section 18 would promote none of these, which is the correct outcome.

**What was tried, with numbers, so it is not re-derived:**

| change | effect |
|---|---|
| Gradient-boosted trees | Worse than logistic regression on the market price alone. Trees bin a strong continuous signal into thresholds and spend capacity on noisy form features. Recorded in `backtest._fit`. |
| Isotonic calibration on top | Measurably worse (0.9655 vs 0.9593). Logistic regression already optimizes log loss directly. Behind `--calibrate`. |
| Shot / shot-on-target / corner form | No help on either market, as ten columns or as four differentials. Reverted; numbers in `features.py`. |
| 4× more history (2005/06 onward) | Closed none of the gap on its own. |
| **Cross-book consensus + outlier** | **The one thing that worked.** Halved to thirded the gap on all three league/market combinations at once. |

Two bugs worth remembering, both found by measuring rather than by reading:
- The model was scored on every test row while the market was scored only on the rows it priced. The unpriced matches are systematically harder, so the "gap" measured which rows each side skipped.
- The ROI confidence interval was computed from aggregate return instead of per-bet profit, and reported EPL h2h as [−0.20%, −0.03%] — an interval excluding zero, exactly the condition Section 18 promotes on. Correctly computed it includes zero.

### Known issues / open decisions for the user

1. **Fabricated rows sit in the working database.** An earlier insert benchmark wrote ~3,200 rows under `provider='bench'` into `odds_quotes`, and integration tests wrote `ek-*` events before they were isolated. The table is append-only by trigger, so removing them means either temporarily disabling that trigger or recreating the volume (losing genuine observations). **Nothing is deleted without your say-so.** They are identifiable: `provider='bench'`, and `events.event_key` starting `ek-`/`e1`/matching `hullcity<hex>`. Integration tests now run against `betterbettor_test`, so no new pollution is being created.
2. **Legacy event keys** from before the canonical-league fix (`soccer_epl:...`, `soccer-england-premier-league:...`) also remain in `events`. Same call as above.
3. The second "Odds API" provider (64-char key, parked as `ODDSAPI_ALT_KEY`) still needs its issuing domain confirmed before a connector can target it. Its quota may relieve the 500/month ceiling.

### Next, in order

- More signal, since the cross-book work showed where it lives: closing-line consensus as a *training target* rather than a feature (predicting where the line moves is a different and easier problem than predicting the match), opponent-adjusted form, promoted/relegated team handling, and per-book bias terms.
- More leagues: E2/E3/SC0/SP1/D1/I1/F1 are all one registry entry plus one `backfill` command each. Each needs a `team_aliases` block.
- Phase 3: Phase A/B lifecycle + paper-trading engine wired to live odds.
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

- Paper-trading only until the Section 18 promotion gate passes. No real-money order ever submits before that.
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
- **Promotion gate (Section 18):** CLV where measurable (else a stricter substitute bar), unit-based ROI with a confidence interval excluding zero, minimum correlation-aware sample size, drawdown checks — gated per market/league, and re-checked continuously (demotion is automatic if a market stops qualifying).
- **Explainability (Section 16) & dashboard (Section 17):** every pick gets a plain-language, template-based reasoning (SHAP-driven; no required LLM dependency) and a calibration-earned confidence tier; dashboard separates raw hit-rate from unit-based P&L and shows phase/gate/safeguard status per market.
- **Real-money execution (Section 19):** single `ExecutionAdapter` interface, one concrete implementation against a bookmaker's official API, recommend-only by default.
- **Suggested stack (Section 20):** Python (pandas/polars, scikit-learn + LightGBM/XGBoost), Postgres/TimescaleDB, an event-stream layer alongside polling, Telethon/Pyrogram, Scrapling, Docker per-service. Explicitly a recommendation, not a requirement. **No required runtime dependency on any LLM/AI API** — the two optional LLM upgrade points (tip parsing, pick explanations) must default to non-AI implementations.

## Delivery order (Section 22)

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

## Session continuity (Section 22)

This build spans many sessions. Commit small and often. Keep this file's "Project status" and phase-progress notes current *during* the session (what's done, what's in-progress and its exact state, open questions for the user, known issues) so a new session can resume from this file plus the repo state without re-explanation.

**Pushing is paused (set 2026-08-22, by the user).** Do **not** run `git push`. Commits accumulate locally as a backlog and the user pushes them in batches, roughly one per day, to spread the history out over time. This overrides Section 22's "push every few commits": that guidance assumed the remote was the resume point, so while pushing is paused the *local* repo plus this file is the resume point instead — and the machine is a single point of failure until the backlog is pushed.

At the end of a session, report the backlog instead of pushing it:

```bash
git rev-list --count origin/master..HEAD    # how many are waiting
git log --oneline origin/master..HEAD       # what they are
```

Baseline: everything up to and including `61dc916` is already on the remote.
