# Better-bettor

A sports-prediction and **paper-trading** research system. It ingests live
odds from several bookmakers, trains calibrated per-market models, logs a
prediction for every outcome, settles them against real results, and grades
each market with a statistical gate to see whether it has a real edge.

## The honest result so far

The bookmakers' closing price beats the model on every one of the 18
league/market combinations tested (9 football leagues × match odds and
over/under 2.5). Six different public-data signals were screened (team news,
line movement, Elo/form, per-book bias, Asian-handicap line bias,
promoted-team handling), and none of them is worth more than the bookmaker's
margin. The gate refuses every market, which is the gate working.

The readable summary is [`docs/LEARNINGS.md`](docs/LEARNINGS.md). The full
write-up of every finding is in [`docs/FINDINGS.md`](docs/FINDINGS.md).

## What it does

- **Ingest** live odds (the-odds-api, Cloudbet) and historical prices/results
  (football-data.co.uk) into an append-only TimescaleDB store
- **Features** built point-in-time, with no look-ahead: Elo, form, rest days,
  de-vigged cross-book consensus
- **Walk-forward backtests** scored against the market, not a coin flip, with
  Bonferroni correction for how many markets were searched
- **Lifecycle per market:** Phase A (observe only) → Phase B (paper bets) →
  Phase C (gate cleared)
- **Closing-line value**, champion/challenger retraining, risk breakers,
  odds-bucket analysis, SHAP-style explanations, a text dashboard
- Runs unattended on **GitHub Actions** every ~28 hours

## Quick start

Requires Python 3.13+, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
cp .env.example .env            # fill in your keys
docker compose up -d            # local TimescaleDB
uv run pytest                   # tests (DB tests skip if the container is down)

uv run python -m better_bettor.backfill epl 2223 2324   # historical seasons
uv run python -m better_bettor.backtest epl             # walk-forward backtest
uv run python -m better_bettor.cycle epl                # ingest → predict → settle
uv run python -m better_bettor.dashboard                # every market at a glance
```

Leagues, providers and markets are configured in
[`config/registry.yaml`](config/registry.yaml).

## Layout

```
src/better_bettor/     the pipeline, one module per stage
  sources/             one connector per data provider
  storage/             schema + database access
config/registry.yaml   leagues, provider keys, team aliases
tests/                 pytest suite
docs/FINDINGS.md       every defect and measurement, in the order found
betting_ml_system_prompt.md   the full specification
```

## What's left (help wanted)

The core pipeline is done: data layer, models, backtests, paper trading,
retraining, dashboard and the always-on loop all work and are tested. What
remains is mostly new data and new sports. If you want to pick one up, open
an issue first so we don't duplicate work.

| # | Task | State | What it needs |
|---|---|---|---|
| 1 | **A signal the market doesn't already have** | Open research | The main open question. Six public-data ideas failed (see FINDINGS). Test new ones with the screening rule below before building anything. |
| 2 | **NBA model** | Odds are being collected | Fetch historical results from balldontlie (free back to 1990), add a basketball feature set, then backtest once a season of odds has accumulated. |
| 3 | **Betting splits / behavioural analysis** | Blocked | A data source that publishes bet-count % vs money % per side. None of the connected providers has it. |
| 4 | **Asian handicap, quarter and integer lines** | Half lines done | Settlement needs half-win, push and half-loss states. |
| 5 | **In-play markets** | Blocked | Historical in-play odds to validate against. The free archive is pre-match only. |
| 6 | **More leagues or sports** | Easy | Add them in `config/registry.yaml`. Watch the API quotas. |

**Screening rule for any new signal:** check whether the betting line already
moves with it, and whether that movement is bigger than the bookmaker's
margin. If the line already moves, the market has priced it in. If the move
is smaller than the margin, it can't make money even if you're first.

## Disclaimer

Research and education only. Nothing here is betting advice, and the results
above say the model does not beat the market. Gamble responsibly, if at all.
