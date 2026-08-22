# Access & Resource Audit (Section 22, Phase 0)

Living document. Per Section 22 this is **re-run before each phase that introduces a new dependency** — not front-loaded. Items are grouped by the phase that actually needs them, so nothing here needs action until its phase is next.

Last updated: 2026-08-22 · Current phase: **0 (audit) → 1 (data layer)**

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

## BLOCKING Phase 1 (data layer + registry + first connectors + validation + hardening basics)

### 1. Odds API key — **the one true blocker** · DECIDED: The Odds API

Phase 1 cannot ingest a real market price without at least one `OddsSource`. **Chosen: The Odds API** (`the-odds-api.com`) — decimal odds native, multi-bookmaker, covers football plus most sports in the Section 3 list, free tier to start (confirm the current request allowance at signup; it is credit-metered, which matters for the Section 21 rate-limit budgeting).

**→ Action on you:** sign up, then give me the key. I'll put it in `.env`, which is already gitignored (Section 21). Don't paste it into a file yourself — hand it over and I'll wire it, so it never lands anywhere tracked.

### 2. Football stats API key

Recommendation: **API-FOOTBALL** (`api-football.com`, or the same API via RapidAPI). Deepest football coverage of the Section 3 stats list — fixtures, lineups, team/player stats, **and injuries**. That last point matters: its injuries + confirmed-lineups endpoints can serve as the first `NewsSource` (Section 3), which means Phase 1 may need **no Scrapling scraping at all**. Free tier is day-metered and small; fine for Phase 1.

Action: sign up, provide key.

### 3. Historical odds + results for Phase 2 backtesting — needs a decision, not a key

**Football-Data.co.uk** provides free CSV downloads (no key) with results and multi-bookmaker odds for European football back to the 1990s. This is the most realistic source of a real Phase 2 training set, since Phase A live data will take weeks to accumulate.

**Section 23 flag, stated explicitly rather than assumed:** these historical files carry **closing odds only**. That means (a) CLV cannot be backtested against them — you would be comparing the closing line to itself — and (b) any Phase 2 backtest using them will **overstate achievable edge**, because real bets get placed at pre-close prices that are generally worse. The Phase 2 backtest must be labelled with this limitation in its output rather than quietly reporting a number that looks better than reality. Sources with true intra-day odds *history* (e.g. Oddsmagnet) are worth investigating before Phase 2, but are not a Phase 1 blocker.

### 4. Git remote — ✅ DONE

Private repo at `github.com/mithilmudaliyar/Better-bettor`, remote wired, initial commit pushed. Kept private for now; can be flipped public later. Section 22's push rhythm is now possible.

### 5. Storage backend — DECIDED: TimescaleDB

**Chosen: TimescaleDB** (Postgres + time-series extensions) in Docker. Section 3 requires append-only tick-level time-series with point-in-time reconstruction, which is the hypertable/compression case exactly; per-second polling across many markets makes that pay off quickly. No action needed from you — it's a container pull at the start of Phase 1.

---

## Not blocking Phase 1 — deferred to the phase that needs it

| Item | Needed for | Notes |
|---|---|---|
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
