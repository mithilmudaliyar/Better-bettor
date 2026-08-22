# Access & Resource Audit (Section 22, Phase 0)

Living document. Per Section 22 this is **re-run before each phase that introduces a new dependency** — not front-loaded. Items are grouped by the phase that actually needs them, so nothing here needs action until its phase is next.

Last updated: 2026-08-22 · Current phase: **1 (data layer) → 2 (features + first model)**

---

## Already available on this machine (verified, no action needed)

| Tool | Version | Notes |
|---|---|---|
| Python | 3.14.4 via `py` launcher | `python` alias not on PATH; uv will manage a pinned interpreter regardless |
| uv | 0.11.7 | Used for dependency + interpreter management |
| Docker | 29.6.1 | Postgres/TimescaleDB and per-service containers (Section 20) |
| gh (GitHub CLI) | authed as `mithilmudaliyar`, `repo` scope | Can create the remote without you doing it manually |

Not present: `psql` client (not needed — we can exec into the container), git remote (see below).

---

## Credential verification results (2026-08-22, tested against live endpoints)

| Key | Result | Detail |
|---|---|---|
| The Odds API | ✅ **200 OK** | Resolved. The first two keys (64 hex chars) belonged to a *different* provider the user calls "Odds API"; the correct `the-odds-api.com` key is 32 hex chars. 80 sports available, 47 of them soccer. **Quota: 500 requests/month** (see below). |
| "Odds API" (separate provider, 64-char keys) | ⏸️ parked | User has access and is happy to include it. Issuing domain still unconfirmed, so no connector can target it yet. Key stored in `.env` as `ODDSAPI_ALT_KEY`. **Worth chasing** — its quota may be far better than The Odds API's 500/month. |
| API-FOOTBALL | ✅ **200 OK** | Account active, plan **Free**, valid to 2027-08-22, **100 requests/day**. |

### ⚠️ The Odds API free tier: 500 requests/month — this collides with the spec's design

Measured from the live response headers (`x-requests-remaining: 499` after one call), not assumed.

**500/month is roughly 16 calls per day.** Section 3 asks the ingestion loop to poll "as close to every second as each API's rate limit allows," and Phase A (Section 11) needs enough resolved shadow predictions to clear its data-sufficiency bar. At 16 calls/day the free tier supports **roughly one snapshot every 90 minutes** — no in-play polling, no event-driven micro-market inference (Section 6), and Phase A accumulation measured in years rather than weeks.

Credit cost scales as *regions × markets* per call, so adding markets or regions multiplies the burn rather than adding to it.

**This does not block Phase 2**, which runs on free historical data. It blocks *live* Phase A/B at any useful rate. Three ways forward, for the user to decide when Phase 3 approaches:
1. **Paid tier** on The Odds API (scales to 20k+/month) — the straightforward fix.
2. **Identify the other "Odds API" provider** already available (see table above) — may carry a better allowance at no extra cost.
3. **Run Phase A deliberately narrow** — one league, headline markets only, low poll rate — accepting slow accumulation to validate the pipeline before paying for volume.

Recorded here rather than discovered later, because it directly shapes the Section 21 rate-limit budgeting design.

### Verified Odds API payload shape (for schema design)

```
event      : id, sport_key, sport_title, commence_time (UTC ISO8601 "Z"), home_team, away_team, bookmakers[]
bookmaker  : key, title, last_update, markets[]
market     : key ("h2h", "h2h_lay", …), last_update, outcomes[]
outcome    : name, price   ← decimal when oddsFormat=decimal (Section 3 requirement satisfied at source)
```

Notes for the normalized schema: `commence_time` and `last_update` are already UTC with a `Z` suffix, satisfying the Section 21 UTC rule without conversion. A sample EPL call returned 14 events × 19 UK bookmakers. **Betfair exchange appears as both back (`h2h`) and lay (`h2h_lay`)** — exchange prices are the sharpest available and worth modelling as distinct from sportsbook prices rather than flattening them together.

### API-FOOTBALL free-plan limits — verified, not assumed

- **Seasons 2022–2024 only.** A current-season request returns `"Free plans do not have access to this season, try from 2022 to 2024."` This makes the free tier **unusable as a live `StatsSource`/`NewsSource`** for Phase A/B, which need current fixtures, lineups, and in-play state.
- **Historical seasons confirmed working** — 2023/24 EPL fixtures return full results, and `/injuries` returns real per-fixture data. So the free tier *is* a usable Phase 2 training source for results + injury context across 3 seasons.
- **`/odds` returns 0 results for historical fixtures.** API-FOOTBALL does not retain an odds archive that far back, so it cannot supply the bet-time prices Phase 2 backtesting needs. This confirms the Section 23 concern from the source side: historical odds must come from elsewhere.
- **100 req/day is far below Section 3's per-second polling target** regardless of season access — relevant to Section 21 rate-limit budgeting even after any upgrade.

**Consequence:** Phase 1 live ingestion is blocked on a valid Odds API key. Phase 2's historical odds gap is best closed by Football-Data.co.uk CSVs (free, no key, closing-odds-only — see item 3 below), which is actionable now.

---

## BLOCKING Phase 1 (data layer + registry + first connectors + validation + hardening basics)

### 1. Odds API key — **the one true blocker** · DECIDED: The Odds API

Phase 1 cannot ingest a real market price without at least one `OddsSource`. **Chosen: The Odds API** (`the-odds-api.com`) — decimal odds native, multi-bookmaker, covers football plus most sports in the Section 3 list, free tier to start (confirm the current request allowance at signup; it is credit-metered, which matters for the Section 21 rate-limit budgeting).

**→ Action on you:** sign up, then give me the key. I'll put it in `.env`, which is already gitignored (Section 21). Don't paste it into a file yourself — hand it over and I'll wire it, so it never lands anywhere tracked.

### 2. Football stats API key

Recommendation: **API-FOOTBALL** (`api-football.com`, or the same API via RapidAPI). Deepest football coverage of the Section 3 stats list — fixtures, lineups, team/player stats, **and injuries**. That last point matters: its injuries + confirmed-lineups endpoints can serve as the first `NewsSource` (Section 3), which means Phase 1 may need **no Scrapling scraping at all**. Free tier is day-metered and small; fine for Phase 1.

Action: sign up, provide key.

### 3. Historical odds + results for Phase 2 backtesting — ✅ DONE, connector live

**Football-Data.co.uk** provides free CSV downloads (no key) with results and multi-bookmaker odds for European football back to the 1990s. This is the most realistic source of a real Phase 2 training set, since Phase A live data will take weeks to accumulate.

**CORRECTION (verified 2026-08-22).** An earlier draft of this document asserted these files carry *closing odds only* and that CLV therefore could not be backtested. **That was wrong** — corrected here rather than left standing, since the Phase 2 plan depended on it.

Verified by downloading the real file (`mmz4281/2324/E0.csv`, 380 matches, 106 columns):

- **Both opening and closing odds are present.** Unprefixed columns (`B365H`, `PSH`, `AvgH`…) are opening prices; `C`-infixed columns (`B365CH`, `PSCH`, `AvgCH`…) are closing prices. Six books (Bet365, bwin, Interwetten, **Pinnacle**, William Hill, VC) plus `Max`/`Avg` aggregates across the market.
- **CLV *is* backtestable** at open→close granularity — and Pinnacle's closing line, present here as `PSCH/PSCD/PSCA`, is the sharpest available CLV benchmark.
- Coverage extends past 1X2 to **Over/Under 2.5** and **Asian Handicap**, opening and closing, so Phase 2 is not restricted to match-winner.
- Also includes per-match stats usable directly as features: shots, shots on target, corners, fouls, cards, half-time score, referee.

**The remaining limitation, stated precisely:** these are **two snapshots (open and close), not a tick-level price path**. So CLV and a coarse open→close drift delta are available, but the richer "market movement over time" feature from Section 8 is not — that only becomes available once live ingestion starts recording its own tick history. Phase 2 output must state which of the two it used rather than implying full path data.

**Built (2026-08-22):** `sources/football_data.py` + `backfill.py`. EPL 2022/23 and 2023/24 are loaded — 760 matches, 32,000 priced outcomes across 1X2, Over/Under 2.5 and Asian handicap, from six books plus Max/Avg. Deliberately stored in `match_results` / `historical_odds` rather than the append-only tick series, because these rows have no honest `observed_at`; see the note at the foot of `schema.sql`. Further seasons are one command each.

**New dependency added for it:** `tzdata` (PyPI, maintained by the CPython release team). Windows ships no system zoneinfo database, and these files publish UK local wall-clock times with no zone marker — without it, `ZoneInfo("Europe/London")` fails and every summer fixture would have to be read as UTC, an hour early.

### 4. Git remote — ✅ DONE

Private repo at `github.com/mithilmudaliyar/Better-bettor`, remote wired, initial commit pushed. Kept private for now; can be flipped public later. Section 22's push rhythm is now possible.

### 5. Storage backend — DECIDED: TimescaleDB

**Chosen: TimescaleDB** (Postgres + time-series extensions) in Docker. Section 3 requires append-only tick-level time-series with point-in-time reconstruction, which is the hypertable/compression case exactly; per-second polling across many markets makes that pay off quickly. No action needed from you — it's a container pull at the start of Phase 1.

---

## Not blocking Phase 1 — deferred to the phase that needs it

| Item | Needed for | Notes |
|---|---|---|
| API-FOOTBALL connector | Phase 2 training context (`StatsSource`/`NewsSource`) | Key verified, free plan covers seasons 2022–2024 at 100 req/day. Not yet built — the football-data.co.uk archive already covers results and odds, so this adds injuries/lineups rather than labels. |
| Scrapling install | First `NewsSource` scraper (late Phase 1 / Phase 2) | You said you'd install and provide it. **Possibly skippable** if API-FOOTBALL's injuries/lineups endpoints cover it — decide once that connector is live. |
| Scrapling allowlist sources (Section 4) | Same as above | Which official team/league sites and sports-news outlets go on the pre-approved list, and whether any need a login/subscription. |
| Additional odds sources (Cloudbet, TheRundown, PropLine, Lumify, etc.) | Phase 8 (micro-markets), Phase 11 (extensibility proof) | PropLine-style player-prop feeds specifically determine how much of the Section 6 micro-market catalog is realistic — general aggregators mostly won't carry "batsman runs" style markets. |
| Sportmonks Cricket key | Phase 8 (cricket micro-markets) | |
| Telegram API ID + hash | Phase 10 (`SignalSource`) | Plus which channels you're already a member of. The Telethon/Pyrogram session file is equivalent to a login token for your account (Section 21) — it gets `.gitignore`d and protected like a credential. |
| Bookmaker with an official documented betting API | Phase 12 (execution adapter) | Hard constraint (Section 2): must be an official documented API, legally available in your jurisdiction. Nothing to do until Phase 11 is done and you've reviewed real simulated results. |
| Deployment target (this machine vs. VPS) | Phase 6 (background service) | Determines Section 21 specifics: network exposure, backup destination, restart mechanism. Default assumption until then: runs on this machine, containerized so a VPS move stays cheap. |
| Database backup destination | Phase 6 | The historical data is the compounding asset (Section 21); losing it restarts the whole learning process. |

---

## Open questions from Section 23 — answer when convenient, none block Phase 1

- **Your jurisdiction**, so gambling-legality constraints can be flagged ahead of any real-money work. Worth answering early even though it's a Phase 12 concern, because it may rule out bookmaker options.
- **Default thresholds** — Phase A time floor and data-sufficiency bars, odds-bucket cutoffs, confidence-tier bands, bankroll/risk limits. Not needed yet; I'll propose defaults with reasoning at Phase 3/5 and you tune from there. All live as configurable constants in one place (Section 18), never scattered magic numbers.
- **Expected concurrent load** — roughly how many live matches/markets at once. Affects event-stream and inference sizing at Phase 8, not Phase 1.

---

## Phase 1 scope, once unblocked

For reference, what the above buys (Section 22 item 1):

- Sport/league registry as config (Section 5) — the single source of truth for what's supported.
- `OddsSource` / `StatsSource` / `NewsSource` interfaces + first connectors, football first.
- Normalized common schema; **all odds converted to decimal at ingestion** (Section 3).
- Append-only raw + normalized storage supporting point-in-time reconstruction (no look-ahead leakage).
- Section 4 validation layer wired in from day one.
- Section 21 hardening basics from day one, not a later pass: secrets in `.env`, sanity bounds (reject decimal odds ≤ 1.0, impossible scores, markets resolving before their event), idempotency keys, UTC everywhere internally.
- Connector parsing unit tests alongside (Section 22 item 13).
