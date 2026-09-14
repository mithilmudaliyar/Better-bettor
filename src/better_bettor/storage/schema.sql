-- Append-only time-series store (Sections 3, 4, 22).
--
-- Design rules this encodes, rather than leaving to application discipline:
--
--   1. TIMESTAMPTZ everywhere. Postgres stores it as UTC; a naive timestamp
--      cannot be inserted without an explicit zone (Section 22).
--   2. odds_quotes and the audit logs are structurally append-only, enforced by
--      trigger. Section 22 wants the audit trail unalterable "whether by a bug
--      or otherwise" — application-level discipline is not that guarantee.
--   3. Sanity bounds live in CHECK constraints as well as in the Python models,
--      because the database is the last line before corruption becomes durable.
--   4. Raw payloads are kept alongside normalized rows so "what did we know at
--      time T" is reconstructable and a parser bug is recoverable rather than
--      permanently lossy.

-- TimescaleDB where it exists, plain Postgres where it does not.
--
-- Every hypertable here is time-partitioning on an append-only table, and at
-- this size that buys nothing: the largest is under a million rows. What it
-- COSTS is portability - most managed Postgres offerings do not carry the
-- extension - and one defect already paid for: a hypertable requires the
-- partitioning column in every unique index, which is why
-- `UNIQUE (idempotency_key, predicted_at)` against a `now()` default could
-- never collide and one prediction was logged fifteen times.
--
-- So the extension is optional. The local Docker image has it and the tables
-- stay hypertables; a managed Postgres without it gets the same tables,
-- unpartitioned, with every constraint, index and trigger identical.
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS timescaledb;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'timescaledb unavailable: tables stay plain Postgres';
END;
$$;

-- Late-binding on purpose: plpgsql does not resolve `create_hypertable` until
-- the body runs, so this parses on a server that has never heard of Timescale.
-- search_path pinned to `public` (not '') because create_hypertable itself
-- has to resolve unqualified - Supabase's linter flags a mutable search_path
-- as a hijack risk (an attacker-created object earlier in the path could
-- shadow what this calls); pg_catalog is always searched regardless, so
-- pg_extension still resolves.
CREATE OR REPLACE FUNCTION maybe_hypertable(tbl TEXT, time_column TEXT)
RETURNS void AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        PERFORM create_hypertable(tbl, time_column, if_not_exists => TRUE);
    END IF;
END;
$$ LANGUAGE plpgsql SET search_path = public;

-- --------------------------------------------------------------------------
-- Append-only guard
-- --------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION refuse_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION
        'table % is append-only: % is not permitted (Section 22 audit trail)',
        TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql SET search_path = '';

-- --------------------------------------------------------------------------
-- Events. Mutable by design: a fixture's kickoff time or status legitimately
-- changes (postponement, abandonment), and that is a correction to a fact
-- about the world, not a rewrite of something we observed.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
    event_key         TEXT PRIMARY KEY,
    sport_key         TEXT NOT NULL,
    league_key        TEXT NOT NULL,
    home_team         TEXT NOT NULL,
    away_team         TEXT NOT NULL,
    commence_time     TIMESTAMPTZ NOT NULL,
    -- Section 22: void/abandoned/cancelled is a distinct settlement state, not
    -- a win or a loss. Enumerated here so it cannot be forgotten downstream.
    status            TEXT NOT NULL DEFAULT 'scheduled'
                      CHECK (status IN ('scheduled','live','finished',
                                        'postponed','abandoned','cancelled')),
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS events_league_commence_idx
    ON events (league_key, commence_time DESC);

-- Provider-specific ids for one event, so the same match from several
-- providers reconciles to one event_key instead of silently becoming two.
CREATE TABLE IF NOT EXISTS event_provider_ids (
    event_key         TEXT NOT NULL REFERENCES events(event_key) ON DELETE CASCADE,
    provider          TEXT NOT NULL,
    provider_event_id TEXT NOT NULL,
    PRIMARY KEY (event_key, provider)
);

-- --------------------------------------------------------------------------
-- Odds ticks. The core append-only series.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS odds_quotes (
    observed_at       TIMESTAMPTZ NOT NULL,
    event_key         TEXT NOT NULL,
    market_key        TEXT NOT NULL,
    outcome_name      TEXT NOT NULL,
    bookmaker_key     TEXT NOT NULL,
    provider          TEXT NOT NULL,
    decimal_odds      DOUBLE PRECISION NOT NULL CHECK (decimal_odds > 1.0),
    point             DOUBLE PRECISION,
    source_updated_at TIMESTAMPTZ,
    is_scraped        BOOLEAN NOT NULL DEFAULT FALSE,
    confirmation      TEXT NOT NULL DEFAULT 'official'
                      CHECK (confirmation IN ('unconfirmed','corroborated','official')),
    -- Section 22 idempotency: a retried request or overlapping scheduler run
    -- cannot double-write, because the same observation collides here.
    idempotency_key   TEXT NOT NULL,
    UNIQUE (idempotency_key, observed_at)
);

SELECT maybe_hypertable('odds_quotes', 'observed_at');

CREATE INDEX IF NOT EXISTS odds_quotes_event_market_idx
    ON odds_quotes (event_key, market_key, observed_at DESC);
-- Drift/CLV must compare like-for-like within one provider: a price from
-- provider A against one from provider B would fabricate market movement.
CREATE INDEX IF NOT EXISTS odds_quotes_provider_idx
    ON odds_quotes (provider, event_key, observed_at DESC);

-- Retention (Section 22, by explicit user decision 2026-09-14, not casual):
-- UPDATE is refused unconditionally, same as every other append-only table.
-- DELETE is refused too UNLESS the row is older than the retention window -
-- so the audit trail is tamper-proof for every row that could still matter
-- (an open fixture, a recent CLV check) and only ages out once it cannot.
-- `retention.py` is the only intended caller, and only after exporting the
-- rows it is about to delete - "removed from Supabase" and "gone" are kept
-- as two different facts, never one.
CREATE OR REPLACE FUNCTION odds_quotes_retention_guard() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' AND OLD.observed_at < now() - INTERVAL '30 days' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION
        'odds_quotes is append-only for rows under 30 days old: % is not permitted (Section 22 audit trail)',
        TG_OP;
END;
$$ LANGUAGE plpgsql SET search_path = '';

CREATE OR REPLACE TRIGGER odds_quotes_append_only
    BEFORE UPDATE OR DELETE ON odds_quotes
    FOR EACH ROW EXECUTE FUNCTION odds_quotes_retention_guard();

-- --------------------------------------------------------------------------
-- Raw payloads, kept so a parser bug is recoverable and point-in-time state is
-- reconstructable (Section 3: store raw + normalized).
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS raw_payloads (
    id            BIGSERIAL,
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider      TEXT NOT NULL,
    endpoint      TEXT NOT NULL,
    league_key    TEXT,
    http_status   INTEGER,
    payload       JSONB,
    PRIMARY KEY (id, fetched_at)
);

SELECT maybe_hypertable('raw_payloads', 'fetched_at');

CREATE OR REPLACE TRIGGER raw_payloads_append_only
    BEFORE UPDATE OR DELETE ON raw_payloads
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

-- --------------------------------------------------------------------------
-- Ingestion runs. Section 3 requires logging what was fetched and why on every
-- run rather than doing it silently; Section 22 needs a "last successful tick"
-- for the health indicator.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingestion_runs (
    id                BIGSERIAL,
    started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at       TIMESTAMPTZ,
    provider          TEXT NOT NULL,
    league_key        TEXT,
    trigger_reason    TEXT NOT NULL,          -- 'scheduled' | 'event_driven' | 'manual'
    -- Explicitly tri-state: a failure is never recorded as a successful run
    -- that happened to find nothing (Section 4).
    outcome           TEXT NOT NULL CHECK (outcome IN ('success','failed','skipped')),
    quotes_written    INTEGER NOT NULL DEFAULT 0,
    quota_remaining   INTEGER,
    detail            TEXT,
    PRIMARY KEY (id, started_at)
);

SELECT maybe_hypertable('ingestion_runs', 'started_at');

-- --------------------------------------------------------------------------
-- Section 4 data-validation-suspect log: every rejected scrape, failed
-- corroboration and outlier-flagged update, reviewable on demand.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS data_validation_log (
    id             BIGSERIAL,
    logged_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider       TEXT NOT NULL,
    league_key     TEXT,
    event_key      TEXT,
    reason         TEXT NOT NULL,   -- 'structural_check_failed' | 'no_corroboration'
                                    -- | 'outlier_shift' | 'scrape_failure' | 'sanity_bound'
    observed       JSONB,           -- what was actually seen
    detail         TEXT,
    reviewed_at    TIMESTAMPTZ,     -- set when a human has looked at it
    PRIMARY KEY (id, logged_at)
);

SELECT maybe_hypertable('data_validation_log', 'logged_at');

-- Deliberately NOT append-only-triggered: `reviewed_at` is meant to be set
-- later. The observation columns are what must not change, and that is
-- enforced by only ever updating reviewed_at from application code.
CREATE INDEX IF NOT EXISTS data_validation_pending_idx
    ON data_validation_log (logged_at DESC) WHERE reviewed_at IS NULL;

-- --------------------------------------------------------------------------
-- Historical archive (football-data.co.uk and similar published datasets).
--
-- Deliberately NOT part of the append-only tick series above, and kept in its
-- own tables rather than folded into odds_quotes, for one reason: these rows
-- have no honest observed_at. The publisher gives an opening and a closing
-- price per match with no timestamp for either. Writing them into odds_quotes
-- would require inventing an observation time, which is exactly the
-- look-ahead-flavoured fabrication Section 3 exists to prevent.
--
-- Consequence for Phase 2, stated here so it cannot be forgotten downstream:
-- CLV and an open->close drift feature ARE derivable from this; a tick-level
-- "market movement over time" feature is NOT. Only live ingestion produces
-- that. Any model trained on these must say which of the two it used.
--
-- Upsertable rather than append-only because they are a published dataset that
-- the publisher itself corrects, not something we observed and must never
-- alter.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS match_results (
    event_key        TEXT PRIMARY KEY,
    league_key       TEXT NOT NULL,
    -- Stored as names, not only as the slugs inside event_key: the feature
    -- store keys per-team state on them, and un-slugging is lossy.
    home_team        TEXT NOT NULL,
    away_team        TEXT NOT NULL,
    kickoff          TIMESTAMPTZ NOT NULL,
    -- False when the source gave only a date. The kickoff is then the start of
    -- that local day, and any "hours before kickoff" feature built from it is
    -- wrong by up to a day — so it is recorded rather than silently assumed.
    kickoff_is_exact BOOLEAN NOT NULL DEFAULT TRUE,
    home_goals       SMALLINT NOT NULL CHECK (home_goals >= 0),
    away_goals       SMALLINT NOT NULL CHECK (away_goals >= 0),
    ht_home_goals    SMALLINT CHECK (ht_home_goals >= 0),
    ht_away_goals    SMALLINT CHECK (ht_away_goals >= 0),
    result           TEXT NOT NULL CHECK (result IN ('H','D','A')),
    -- Shots, corners, cards, referee: match-level context the publisher ships
    -- alongside the score. Schemaless because the column set varies by league
    -- and season, and inventing zeros for a league that does not report them
    -- would be indistinguishable from a genuine zero.
    stats            JSONB NOT NULL DEFAULT '{}'::jsonb,
    provider         TEXT NOT NULL,
    source_file      TEXT,
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- For databases created before these columns existed. There is no migration
-- tool yet; when there is, this moves into it.
ALTER TABLE match_results ADD COLUMN IF NOT EXISTS home_team TEXT;
ALTER TABLE match_results ADD COLUMN IF NOT EXISTS away_team TEXT;

CREATE INDEX IF NOT EXISTS match_results_league_kickoff_idx
    ON match_results (league_key, kickoff DESC);

CREATE TABLE IF NOT EXISTS historical_odds (
    event_key        TEXT NOT NULL,
    bookmaker_key    TEXT NOT NULL,
    market_key       TEXT NOT NULL,
    outcome_name     TEXT NOT NULL,
    point            DOUBLE PRECISION,
    -- Either may be absent: a book that did not price the match at open, or a
    -- line the publisher never closed. NULL means "not published", never 0.
    open_odds        DOUBLE PRECISION CHECK (open_odds > 1.0),
    close_odds       DOUBLE PRECISION CHECK (close_odds > 1.0),
    provider         TEXT NOT NULL,
    source_file      TEXT,
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- NULLS NOT DISTINCT so the 1X2 rows, whose point is NULL, still collide
    -- on re-import instead of duplicating on every backfill.
    UNIQUE NULLS NOT DISTINCT (event_key, bookmaker_key, market_key, outcome_name, point)
);

CREATE INDEX IF NOT EXISTS historical_odds_event_idx
    ON historical_odds (event_key, market_key);

-- --------------------------------------------------------------------------
-- Phase A/B/C lifecycle and paper trading (Sections 11, 12, 13).
--
-- One table for predictions and bets, not two. Section 11 is explicit: a Phase
-- A shadow prediction is structurally a settled bet with a stake of zero, and
-- keeping them in one place is what lets the same calibration, bucketing and
-- CLV machinery run across both phases without special-casing.
--
-- Predictions and settlements are separate tables because settling is not a
-- correction to what was predicted. Folding the result back into the
-- prediction row would mean UPDATEing the audit trail, and Section 22 wants
-- that trail unalterable "whether by a bug or otherwise".
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS predictions (
    id                    BIGSERIAL,
    predicted_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_key             TEXT NOT NULL,
    league_key            TEXT NOT NULL,
    market_key            TEXT NOT NULL,
    outcome_name          TEXT NOT NULL,
    -- Which model said this. Section 12 keeps the bankroll continuous across
    -- versions but still attributes each bet, so per-version performance stays
    -- analyzable after a promotion.
    model_version         TEXT NOT NULL,
    phase                 TEXT NOT NULL CHECK (phase IN ('A','B','C')),
    predicted_probability DOUBLE PRECISION NOT NULL
                          CHECK (predicted_probability > 0
                                 AND predicted_probability < 1),
    -- The live price as it stood at prediction time (Section 11). Without this
    -- a Phase A prediction has nothing to bucket or compute CLV against, and
    -- the Phase A exit check becomes impossible to evaluate.
    odds_at_prediction    DOUBLE PRECISION NOT NULL CHECK (odds_at_prediction > 1.0),
    bookmaker_key         TEXT NOT NULL,
    -- What the MARKET thought, de-vigged, at the same moment: the cross-book
    -- consensus the model was compared against. Nullable, because rows written
    -- before this column existed genuinely do not have it and must not be
    -- given a reconstructed one.
    --
    -- It is stored rather than derived later because it is NOT derivable from
    -- the rest of the row. `odds_at_prediction` is the BEST price across books
    -- (that is the price the bet could have been taken at), so de-vigging the
    -- logged outcomes of one fixture de-vigs a best-of-N book whose overround
    -- is near zero - a different quantity wearing the same name, and one that
    -- would inflate every edge computed from it. Section 15's confidence tiers
    -- and every edge display need the real one.
    -- The bound lives in the ALTER below rather than here, so that a database
    -- created fresh and one upgraded in place end up with the SAME constraint.
    -- Written inline it would apply only to new databases, and this file would
    -- describe two schemas that differ in what they refuse.
    market_probability    DOUBLE PRECISION,
    -- True when a club in this fixture had fewer prior results than the form
    -- window, so every non-price feature the model received was imputed. The
    -- flag is computed at prediction time and was, until 2026-08-28, reported
    -- as a tick-log note and then discarded - leaving Section 15's
    -- recommendation panel ranking such fixtures with no way to say so. They
    -- rank high rather than at random: with the non-price half defaulted, the
    -- model's disagreement with the price is largest exactly where it knows
    -- least. Nullable for the same reason as the column above; NULL is "not
    -- recorded", never "had history".
    insufficient_history  BOOLEAN,
    -- Zero in Phase A by definition. A stake here is a simulated stake; real
    -- money never reaches this table (Section 2).
    stake                 DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (stake >= 0),
    idempotency_key       TEXT NOT NULL,
    PRIMARY KEY (id, predicted_at),
    UNIQUE (idempotency_key, predicted_at)
);

-- For databases created before the column existed. Existing rows keep NULL,
-- which reads as "not recorded" everywhere downstream rather than as zero.
ALTER TABLE predictions
    ADD COLUMN IF NOT EXISTS market_probability DOUBLE PRECISION;

ALTER TABLE predictions
    ADD COLUMN IF NOT EXISTS insufficient_history BOOLEAN;

-- Section 22's sanity bounds, applied on both paths. Postgres has no
-- ADD CONSTRAINT IF NOT EXISTS, and this file is re-run against live
-- databases, so the guard is explicit rather than tolerated as an error.
--
-- NOT VALID is deliberate and is not a weaker constraint for new data: Postgres
-- enforces it on every INSERT and UPDATE either way. What it skips is the
-- retroactive scan of rows already written. That matters here because
-- `predictions` is append-only by trigger, so a pre-existing violation could
-- not be corrected without disabling the audit trail's own guard - and the
-- schema file would then refuse to apply, on every future run, to any database
-- that ever accepted one bad row. Guarding the future without rewriting the
-- past is the same rule the append-only trigger exists to enforce.
DO $$
BEGIN
    ALTER TABLE predictions ADD CONSTRAINT predictions_market_probability_range
        CHECK (market_probability IS NULL
               OR (market_probability > 0 AND market_probability < 1))
        NOT VALID;
EXCEPTION
    WHEN duplicate_object THEN NULL;
END
$$;

SELECT maybe_hypertable('predictions', 'predicted_at');

CREATE INDEX IF NOT EXISTS predictions_market_idx
    ON predictions (league_key, market_key, predicted_at DESC);
CREATE INDEX IF NOT EXISTS predictions_event_idx ON predictions (event_key);

CREATE OR REPLACE TRIGGER predictions_append_only
    BEFORE UPDATE OR DELETE ON predictions
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

CREATE TABLE IF NOT EXISTS settlements (
    settled_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    prediction_id BIGINT NOT NULL,
    -- Section 12/21: void is a distinct state, not a win and not a loss. A
    -- voided bet returns the stake and must not count as either in the
    -- win-rate statistics.
    result        TEXT NOT NULL CHECK (result IN ('won','lost','void')),
    -- Total returned including stake: price x stake on a winner, 0 on a loser,
    -- the stake back on a void. Zero-stake Phase A rows return zero and still
    -- carry a result, which is the whole point of recording them.
    returned      DOUBLE PRECISION NOT NULL CHECK (returned >= 0),
    -- The closing price for this selection, where one exists. Section 19 grades
    -- on CLV where measurable; NULL means not measurable, never "no CLV".
    closing_odds  DOUBLE PRECISION CHECK (closing_odds > 1.0),
    PRIMARY KEY (prediction_id, settled_at)
);

SELECT maybe_hypertable('settlements', 'settled_at');

CREATE OR REPLACE TRIGGER settlements_append_only
    BEFORE UPDATE OR DELETE ON settlements
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

-- --------------------------------------------------------------------------
-- Bankroll as an append-only ledger, not a mutable balance (Section 12).
--
-- The balance is derived from the ledger rather than stored, so a bankroll
-- reset is an event in the history instead of an erasure of it. Section 13
-- requires every performance statistic to be computed from the full bet log
-- across every reset — a stored balance makes that easy to get wrong and
-- impossible to audit.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bankroll_events (
    id            BIGSERIAL,
    occurred_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    league_key    TEXT NOT NULL,
    market_key    TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('open','stake','settle','reset')),
    delta         DOUBLE PRECISION NOT NULL,
    balance_after DOUBLE PRECISION NOT NULL,
    prediction_id BIGINT,
    detail        TEXT,
    PRIMARY KEY (id, occurred_at)
);

SELECT maybe_hypertable('bankroll_events', 'occurred_at');

CREATE INDEX IF NOT EXISTS bankroll_events_market_idx
    ON bankroll_events (league_key, market_key, occurred_at DESC);

CREATE OR REPLACE TRIGGER bankroll_events_append_only
    BEFORE UPDATE OR DELETE ON bankroll_events
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

-- --------------------------------------------------------------------------
-- Lifecycle phase per market/league (Section 11), as a history rather than a
-- current value. Section 19 demotes a market automatically when it stops
-- meeting the gate, so "what phase is this market in" has to be answerable for
-- any point in the past, not just now.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS market_phase (
    league_key  TEXT NOT NULL,
    market_key  TEXT NOT NULL,
    phase       TEXT NOT NULL CHECK (phase IN ('A','B','C')),
    entered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Why it moved. A phase change with no stated reason is not auditable, and
    -- Section 11 makes both entry and demotion criteria explicit.
    reason      TEXT NOT NULL,
    PRIMARY KEY (league_key, market_key, entered_at)
);

CREATE OR REPLACE TRIGGER market_phase_append_only
    BEFORE UPDATE OR DELETE ON market_phase
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();


-- ---------------------------------------------------------------------------
-- Section 10: champion/challenger, and the quarantine that keeps a failed
-- challenger reviewable instead of deleted.
-- ---------------------------------------------------------------------------

-- Every model that has ever driven picks, or tried to. Section 22 requires
-- model versions in the audit trail alongside the predictions they produced,
-- and `predictions.model_version` is a bare string — this is what gives that
-- string a lineage, a training window, and a reason for existing.
CREATE TABLE IF NOT EXISTS model_versions (
    league_key      TEXT NOT NULL,
    market_key      TEXT NOT NULL,
    version         TEXT NOT NULL,
    -- 'challenger' is the state every model starts in. Nothing becomes champion
    -- without passing the gate, so a row can never be born promoted.
    role            TEXT NOT NULL CHECK (role IN ('champion', 'challenger', 'retired')),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    trained_rows    INTEGER NOT NULL CHECK (trained_rows > 0),
    trained_through TIMESTAMPTZ NOT NULL,
    -- What actually defines this model: window, feature set, parameters. Stored
    -- rather than reconstructed, because the code that built it will change and
    -- a version whose definition can only be recovered by reading an old commit
    -- is not an audit trail.
    spec            JSONB NOT NULL,
    reason          TEXT NOT NULL,
    PRIMARY KEY (league_key, market_key, version, role, recorded_at)
);

CREATE OR REPLACE TRIGGER model_versions_append_only
    BEFORE UPDATE OR DELETE ON model_versions
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

CREATE INDEX IF NOT EXISTS model_versions_current_idx
    ON model_versions (league_key, market_key, role, recorded_at DESC);

-- The Section 10 overfit-suspect log. A challenger that fails the gate is
-- QUARANTINED, never discarded: more data may yet resolve whether it was signal
-- or noise, and a deleted challenger cannot be re-tried or reviewed.
CREATE TABLE IF NOT EXISTS overfit_suspects (
    id              BIGSERIAL,
    logged_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    league_key      TEXT NOT NULL,
    market_key      TEXT NOT NULL,
    challenger      TEXT NOT NULL,
    champion        TEXT NOT NULL,
    -- Challenger minus champion validation log loss. Negative is an
    -- improvement, because lower loss is better — signed this way round so the
    -- interval below reads the same direction as the metric.
    delta           DOUBLE PRECISION NOT NULL,
    ci_low          DOUBLE PRECISION NOT NULL,
    ci_high         DOUBLE PRECISION NOT NULL,
    -- Section 10 names this explicitly: how far the challenger's training score
    -- ran ahead of its validation score. A large divergence with a small delta
    -- is the signature of fitting noise.
    train_validation_divergence DOUBLE PRECISION,
    validation_rows INTEGER NOT NULL CHECK (validation_rows >= 0),
    window_start    TIMESTAMPTZ,
    window_end      TIMESTAMPTZ,
    -- What changed since the champion. Free text on purpose: the useful answer
    -- is "rolling window instead of expanding", not a diff.
    changed         TEXT NOT NULL,
    -- How many consecutive times this challenger has now failed. Section 10
    -- retires only after a configurable number, and retirement is a logged
    -- decision rather than a silent drop.
    attempt         INTEGER NOT NULL CHECK (attempt >= 1),
    outcome         TEXT NOT NULL CHECK (outcome IN ('quarantined', 'retired')),
    PRIMARY KEY (id, logged_at)
);

CREATE OR REPLACE TRIGGER overfit_suspects_append_only
    BEFORE UPDATE OR DELETE ON overfit_suspects
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

CREATE INDEX IF NOT EXISTS overfit_suspects_lookup_idx
    ON overfit_suspects (league_key, market_key, challenger, logged_at DESC);


-- ---------------------------------------------------------------------------
-- Section 11: the autopilot toggle, and Section 22's watchdog.
-- ---------------------------------------------------------------------------

-- Every flip of the toggle, append-only, with who and why. A single mutable
-- boolean would answer "is it on?" and nothing else; the question that gets
-- asked after an unattended week is "when did it stop, and did someone stop
-- it" — which needs the history, not the state.
--
-- There is deliberately no row here at install time. Absent means the toggle
-- has never been flipped, which reads as OFF: Section 2 forbids anything
-- starting itself, and a default-on toggle is exactly that.
CREATE TABLE IF NOT EXISTS autopilot_log (
    changed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    enabled     BOOLEAN NOT NULL,
    -- Free text. "starting the epl observation loop" is the useful answer.
    reason      TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'cli',
    PRIMARY KEY (changed_at)
);

CREATE OR REPLACE TRIGGER autopilot_log_append_only
    BEFORE UPDATE OR DELETE ON autopilot_log
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();
