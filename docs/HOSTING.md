# Running the loop without a laptop

The Phase A loop does **~8 minutes of work every 28 hours**. It is awake 0.5%
of the time. It became a daemon because it started life on a machine that was
already on — nothing about the work requires one, and a laptop that closes
cannot provide one.

This file is the migration off it. Two halves: where the tick runs, and where
the database lives.

## 1. Where the tick runs — done, no account needed

`.github/workflows/observation-loop.yml` fires every 4 hours and runs
`service run --once --if-due`, which ticks only when
`service.CONFIGURED_INTERVAL_SECONDS` says one is due and exits 0 otherwise.

**Why not a daily cron.** cron cannot express 28 hours. Daily is **540**
the-odds-api credits a month against a cap of **500** — the exact overrun the
28-hour cadence exists to avoid. Restating the interval in a crontab would
also put this system's most consequential operating parameter in a second
place, which is a defect this repo has already found three times.

Cost: ~8 min per real tick, at most one per 28h, plus seconds per not-due run
— roughly **250 of the 2,000 free minutes** a private repo gets per month.

**Secrets to add** (Settings → Secrets and variables → Actions):

| secret | from |
|---|---|
| `DATABASE_URL` | Supabase → Connect → **Session pooler** URI |
| `ODDS_API_KEY` | `.env` |
| `CLOUDBET_AFFILIATE_KEY` | `.env` |
| `ODDSAPI_ALT_KEY` | `.env` |
| `API_FOOTBALL_KEY` | `.env` |

Use the **session pooler** connection string, not the direct one: Actions
runners are IPv4-only and Supabase's direct host is IPv6.

## 2. Where the database lives — needs one decision

TimescaleDB is no longer required. The schema attempts the extension, treats
its absence as a NOTICE, and partitions only where it exists — verified by
applying it to a bare `postgres:17-alpine` with **38/38 DB integration tests
passing** and zero extensions installed.

### What has to fit in 500 MB

Measured 2026-08-28, total **1,157 MB**:

| table | size | what it is |
|---|---|---|
| `historical_odds` | 680 MB | the archive. **Re-downloadable free** from football-data.co.uk |
| `odds_quotes` | 369 MB | live prices, growing every tick |
| `match_results` | 53 MB | training labels. **Re-downloadable free** |
| `raw_payloads` | 42 MB | provider responses, kept for reconstruction |
| everything irreplaceable | **~1.5 MB** | predictions, settlements, phases, bankroll, model versions |

**The part that cannot be recovered is under two megabytes.** Everything
large is either re-fetchable for free or re-accumulates on its own.

### Where the space actually goes, and it is not the archive

`odds_quotes`, split by whether anything downstream reads the row:

| | rows | share |
|---|---|---|
| markets nothing consumes | 449,235 | **76%** |
| modelled markets | 141,961 | 24% |
| …of those, the wrong line (O/U 1.5, 3.5, 4.5 …) | 28,342 | |
| **actually read by the pipeline** | **~114,000** | **19%** |

**81% of that 369 MB is normalised rows for markets no model, prediction or
settlement ever touches** — cloudbet ships ~56 markets per fixture and two are
modelled. `raw_payloads` already holds the provider's original response, so
`catalog` can still answer "what is being quoted" without them.

This is the same question three guards now ask elsewhere: *is this a selection
the pipeline consumes.*

### The trim that fits

| keep | drop | result |
|---|---|---|
| archive from **2019/20** on | pre-2019 seasons | 1.00M of 1.86M price rows |
| `h2h` + `totals` | `asian_handicap` (268k rows) | ~736k rows ≈ **270 MB** |
| `match_results` 2019+ | earlier | ≈ **18 MB** |
| `odds_quotes` for modelled markets | the other 81% | ≈ **70 MB** |
| `raw_payloads`, recent only | older than 30 days | ≈ **20 MB** |
| everything else | — | ~2 MB |
| | | **≈ 380 MB**, with headroom |

**Why this costs little.** CLAUDE.md already records that 4× more history
closed none of the model's gap; that h2h prices begin in 2012 and totals in
2019, so pre-2019 folds train a totals model **with no price column at all**;
and that `asian_handicap` is deliberately modelled-but-not-registered because
it cannot reach the gate's sample floor before ~2032. The trim removes the
rows that were already producing the misleading half of the totals numbers.

**Growth after the move — measured, and worse than "eventually".**

| | per day | per month |
|---|---|---|
| every market (the default) | ~30,000 rows, 19 MB | **~570 MB** |
| consumed markets only | ~5,700 rows, 3.5 MB | ~105 MB |

The default would spend the entire 500 MB **inside a month**, starting from
empty. So the workflow sets `BB_STORE_UNMODELLED=0`, which normalises only
what `canonical` can translate — the LINE included, since Over 2.5 is modelled
and Over 3.5 is a different market. `raw_payloads` still stores the provider's
original response, so the observation is never lost; only its normalised copy.

**It is off by default**, so nothing changes on a machine with a disk that
wants the full `catalog` report — which is how the Asian handicap opportunity
was found, and not something to take away silently. The dropped count is
printed on every tick rather than being quiet about it.

## 3. Running the migration

It is one command. `migrate.py` applies the schema, copies the irreplaceable
rows and prints the backfill command it deliberately skips.

1. Create the Supabase project; copy the **session pooler** URI into `.env` as
   a NEW line `SUPABASE_URL=…` — *not* replacing `DATABASE_URL`, so the laptop
   loop keeps running until cutover is proven.
2. See what would move, writing nothing:
   `uv run python -m better_bettor.migrate`
3. Do it: `uv run python -m better_bettor.migrate --apply`
4. Backfill the archive into the target — the command is printed by step 2.
5. Add the secrets above, then **Actions → observation loop → Run workflow** to
   prove it end to end.
6. Only then stop the laptop loop: kill `python -m better_bettor.service run`
   and remove the Startup-folder shim.

**Rehearsed, not theorised.** The whole thing was run against a throwaway
`postgres:17-alpine` standing in for Supabase: **144,853 rows in 12.6 s**, row
counts and float sums identical on both sides, `service status` and
`status epl` rendering the same numbers from the target as from the source,
and a second `--apply` copying zero — so a dropped connection is fixed by
running it again.

The rehearsal earned itself immediately. The first attempt failed on
`predictions`: this store grew `insufficient_history` by `ALTER TABLE`, which
appends, while a database built from `schema.sql` gets it from `CREATE TABLE`,
in the middle — and binary `COPY` is **positional**. It failed loudly only
because the types happened to disagree; two `TEXT` columns swapped would have
copied silently into the wrong fields. It copies by column NAME now, and names
any column the target lacks instead of dropping it quietly.

**Do 5 before 6.** A migration that stops the old loop first has no way back
if the new one cannot reach the database, and the failure is silent — the
heartbeat is a row in the database that is down.
