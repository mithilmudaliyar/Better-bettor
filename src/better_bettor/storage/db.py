"""Storage writer (Sections 3, 4, 22).

Deliberate choices, because each of them is a place this could quietly go wrong:

  - Quotes are inserted with ON CONFLICT DO NOTHING against the idempotency
    key. A retried request or an overlapping scheduler run is therefore safe,
    and the returned count reflects rows *actually written* rather than rows
    attempted (Section 22 idempotency).
  - Events are upserted, quotes never are. An event's kickoff time legitimately
    changes; an observed price does not.
  - Validation issues are written even when nothing was accepted. A run that
    rejected everything must leave evidence, not an empty table that looks
    like a quiet success (Section 4).
  - Every run records success/failed/skipped explicitly, so the Section 22
    "last successful tick" health indicator cannot be faked by a failing loop.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from better_bettor.features import MARKETS, MATCH_ODDS, MAX_PLAUSIBLE_OVERROUND
from better_bettor.models import (
    Event,
    HistoricalOdds,
    MatchResult,
    OddsQuote,
    require_utc,
)
from better_bettor.validation import ValidationIssue


def reject_transaction_pooler(dsn: str, *, var: str) -> str:
    """Refuse a Supabase *transaction* pooler DSN, and say which one to use.

    Both halves of the mistake come from one paste of the dashboard's Prisma
    snippet, and only one of them is loud. `?pgbouncer=true` is a Prisma
    parameter psycopg cannot parse, so it dies at connect time with
    `invalid URI query parameter` and names nothing actionable - it cost this
    loop 24 hours of silence on 2026-08-31, retrying every 60s while the
    watchdog could not report it because the heartbeat is a row in the database
    it could not reach. Strip that parameter and port 6543 connects *fine*,
    then breaks psycopg's automatic prepared statements later, per query.
    The second is the one worth a guard: it has no error message at all.

    Checked on the string rather than on parsed conninfo because the pgbouncer
    form does not survive parsing, and this must catch it too.
    """
    if "pgbouncer" in dsn or ":6543/" in dsn or "port=6543" in dsn:
        raise RuntimeError(
            f"{var} points at Supabase's TRANSACTION pooler (port 6543). Use the\n"
            "SESSION pooler - same host, port 5432, and no ?pgbouncer=true:\n"
            f"  {var}=postgresql://...@...pooler.supabase.com:5432/postgres\n"
            "psycopg promotes a repeated query to a prepared statement and\n"
            "transaction-mode pooling cannot carry those across connections."
        )
    return dsn


def connection_string() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Secrets live in .env (Section 22); "
            "load it before connecting rather than hardcoding a fallback."
        )
    return reject_transaction_pooler(url, var="DATABASE_URL")


# A connection that cannot be established quickly against a local container is
# broken, not slow. Without this the driver waits on the OS TCP timeout, which
# on Windows means ~130s per attempt when the host resolves to IPv6 first while
# Docker binds only IPv4 — a stall that reads as a hung pipeline rather than a
# misconfiguration. Prefer 127.0.0.1 over "localhost" in DATABASE_URL for the
# same reason.
DEFAULT_CONNECT_TIMEOUT = 10


@contextmanager
def connect(dsn: str | None = None, *, connect_timeout: int = DEFAULT_CONNECT_TIMEOUT):
    with psycopg.connect(dsn or connection_string(), connect_timeout=connect_timeout) as conn:
        yield conn


@dataclass(frozen=True)
class WriteCounts:
    events: int = 0
    quotes: int = 0
    issues: int = 0


def upsert_events(conn: psycopg.Connection, events: Iterable[Event]) -> int:
    rows = list(events)
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO events (event_key, sport_key, league_key, home_team,
                                away_team, commence_time, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_key) DO UPDATE
                SET commence_time = EXCLUDED.commence_time,
                    -- A postponement is a correction to a fact about the
                    -- world, which the table comment says it is built for.
                    -- Never downgraded back to 'scheduled', though: one
                    -- provider still listing a fixture as tradeable must not
                    -- undo another's postponement, and the loop ingests from
                    -- several providers per tick in an order nobody controls.
                    status        = CASE
                                      WHEN EXCLUDED.status = 'scheduled'
                                        THEN events.status
                                      ELSE EXCLUDED.status
                                    END,
                    updated_at    = now()
            """,
            [
                (e.event_key, e.sport_key, e.league_key, e.home_team, e.away_team,
                 e.commence_time, e.status.value)
                for e in rows
            ],
        )
        # Provider ids are recorded separately so one event can carry an id from
        # every provider that supplied it — the basis of cross-provider identity.
        provider_rows = [
            (e.event_key, e.provenance.provider, e.provider_event_id)
            for e in rows
            if e.provider_event_id
        ]
        if provider_rows:
            cur.executemany(
                """
                INSERT INTO event_provider_ids (event_key, provider, provider_event_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (event_key, provider) DO UPDATE
                    SET provider_event_id = EXCLUDED.provider_event_id
                """,
                provider_rows,
            )
    return len(rows)


# One Cloudbet competition fetch yields ~3,200 quotes across ~9 matches, and
# that is a single league at one instant. executemany() costs a network round
# trip per row, which measured at >120s for one such batch against a local
# container — unusable for a loop that is meant to poll continuously.
# Multi-row VALUES turns that into one round trip per chunk.
_INSERT_CHUNK = 500

_QUOTE_COLUMNS = (
    "observed_at, event_key, market_key, outcome_name, bookmaker_key, provider, "
    "decimal_odds, point, source_updated_at, is_scraped, confirmation, idempotency_key"
)
_QUOTE_PLACEHOLDER = "(" + ", ".join(["%s"] * 12) + ")"


def insert_quotes(conn: psycopg.Connection, quotes: Iterable[OddsQuote]) -> int:
    """Append quotes idempotently. Returns rows genuinely written.

    A duplicate is silently skipped by design, but the count tells the caller it
    was skipped — so a loop that is re-reading the same snapshot shows up as
    zero writes rather than as apparent progress.
    """
    rows = list(quotes)
    if not rows:
        return 0

    written = 0
    with conn.cursor() as cur:
        for start in range(0, len(rows), _INSERT_CHUNK):
            chunk = rows[start : start + _INSERT_CHUNK]
            # Only placeholders are interpolated into the SQL text; every value
            # is still bound as a parameter.
            values_sql = ", ".join([_QUOTE_PLACEHOLDER] * len(chunk))
            params: list[Any] = []
            for q in chunk:
                params.extend(
                    (
                        q.observed_at, q.event_key, q.market_key, q.outcome_name,
                        q.bookmaker_key, q.provenance.provider, q.decimal_odds, q.point,
                        q.source_updated_at, q.provenance.is_scraped,
                        str(q.provenance.confirmation), q.idempotency_key,
                    )
                )
            cur.execute(
                f"INSERT INTO odds_quotes ({_QUOTE_COLUMNS}) VALUES {values_sql} "
                "ON CONFLICT (idempotency_key, observed_at) DO NOTHING",
                params,
            )
            written += max(cur.rowcount, 0)
    return written


def consecutive_price_changes(
    conn: psycopg.Connection,
    provider: str,
    league_key: str,
    *,
    since: datetime,
    max_overround: float = MAX_PLAUSIBLE_OVERROUND,
) -> list[tuple[str, str, str, str, float | None, float, float]]:
    """Each selection's newest price and the one before it, where they differ.

    Feeds Section 4's outlier gate. Returns pairs rather than a verdict on
    purpose: the threshold and the wording of the issue live in
    `validation.check_price_shift`, and a second copy in SQL would drift from it
    silently - which is the whole failure mode that gate exists to catch.

    Only selections whose price actually moved are returned, because almost
    none do on a given tick and the caller would otherwise walk thousands of
    unchanged rows to find a handful.

    `point` is returned as well as partitioned on. The caller needs it to ask
    whether the selection belongs to a market this pipeline models at all -
    and the line is half of that question, exactly as it is here.

    Restricted to fixtures that have not kicked off, for the same reason: an
    in-play price is not an anomaly, and nothing downstream reads one.

    And to books whose own prices sum to a plausible overround at BOTH
    observations - see `max_overround`. An exchange quotes best-available, so
    an unmatched selection sits at the far end of the ladder and the numbers
    stop being one market; comparing against that is comparing against an
    artefact rather than a price.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH ranked AS (
                SELECT q.event_key, q.market_key, q.outcome_name, q.bookmaker_key,
                       q.decimal_odds, q.observed_at,
                       q.point,
                       row_number() OVER (
                           -- `point` is part of the identity, not a detail of
                           -- it. Without it a handicap that moved -2 to -2.25
                           -- reads as a near-total price collapse on one bet,
                           -- and the first live run of this gate logged 42
                           -- such phantoms in a single league. CLAUDE.md said
                           -- so already about the archive: flattening by
                           -- outcome name puts two different questions under
                           -- one name.
                           PARTITION BY q.event_key, q.market_key, q.outcome_name,
                                        q.bookmaker_key, q.point
                           ORDER BY q.observed_at DESC
                       ) AS rn
                FROM odds_quotes q
                JOIN events e ON e.event_key = q.event_key
                WHERE q.provider = %s AND e.league_key = %s
                  -- Pre-match only. In play a book collapses a price to 1.01
                  -- or blows it out to 180 because the match is happening,
                  -- which is the market working rather than an anomaly to
                  -- review - and 71 of the 94 flags this gate produced on
                  -- modelled markets over one week were exactly that, on
                  -- fixtures that had already kicked off. `predict` reads a
                  -- 72h FUTURE window, so those quotes are never consumed by
                  -- anything either.
                  AND e.commence_time > now()
            )
            , priced AS (
                -- The book's own overround at each observation, over the
                -- outcomes it priced at that rank. `_fair_probabilities`
                -- applies this bound before de-vigging; the gate has to apply
                -- it at BOTH ends, because the incoherent side is usually the
                -- OLDER one - an exchange ladder that has since filled in.
                -- Measured: betfair's Brighton-Leeds h2h was 1.7150 when the
                -- Draw sat at 1.08 and 1.0507 one observation later, so a
                -- filter looking only at the newest prices called the book
                -- healthy and passed the artefact through. All 23 flags that
                -- survived the other two clauses were this.
                SELECT *, sum(1.0 / decimal_odds) OVER (
                             PARTITION BY event_key, market_key,
                                          bookmaker_key, point, rn
                         ) AS overround
                FROM ranked
            )
            SELECT curr.event_key, curr.market_key, curr.outcome_name,
                   curr.bookmaker_key, curr.point,
                   prev.decimal_odds, curr.decimal_odds
            FROM priced curr
            JOIN priced prev
              ON prev.event_key = curr.event_key
             AND prev.market_key = curr.market_key
             AND prev.outcome_name = curr.outcome_name
             AND prev.bookmaker_key = curr.bookmaker_key
             AND prev.point IS NOT DISTINCT FROM curr.point
             AND prev.rn = 2
            WHERE curr.rn = 1
              AND curr.observed_at >= %s
              AND curr.decimal_odds <> prev.decimal_odds
              -- An INCOMPLETE book sums low and is kept, which is the safe
              -- direction: this excludes prices that cannot be read, and must
              -- not exclude ones we simply have not seen all of.
              AND curr.overround <= %s
              AND prev.overround <= %s
            """,
            (provider, league_key, since, max_overround, max_overround),
        )
        return [
            (
                event, market, outcome, book,
                None if point is None else float(point),
                float(previous), float(current),
            )
            for event, market, outcome, book, point, previous, current
            in cur.fetchall()
        ]


def last_reported_revision(conn: psycopg.Connection, provider: str) -> str | None:
    """The code revision the running loop last stamped on a heartbeat.

    None when no heartbeat carries one, which is the honest answer in the two
    cases that produce it: a loop started before this was written, and a loop
    that is not running at all. Neither is "up to date".

    Scanned over the recent rows rather than the newest one, because on a tick
    the newest service row is the tick itself and only the heartbeat carries
    the stamp.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT detail FROM ingestion_runs "
            "WHERE provider = %s AND detail LIKE 'rev %%' "
            "ORDER BY finished_at DESC NULLS LAST LIMIT 1",
            (provider,),
        )
        row = cur.fetchone()
    if row is None or not row[0]:
        return None
    return row[0].split(" ", 1)[1].split(" |", 1)[0].strip() or None


def pending_validation_issues(
    conn: psycopg.Connection, *, limit: int = 5
) -> tuple[list[tuple[str, int, datetime]], list[tuple[datetime, str, str, str]]]:
    """Section 4's suspect log, which had no reader in the package at all.

    The schema carries a partial index - `WHERE reviewed_at IS NULL` - built
    for exactly this query, and the query was never written. That is the
    sharpest form of the rule this codebase keeps rediscovering: not a guard
    described but not invoked, but a guard invoked, writing rows, with nothing
    looking at them.

    It cost two defects. 102 genuine entries sat unread for two days, and they
    contained an exchange producing incoherent 1X2 books that were being
    averaged into `consensus_prob_*` - the model's most important input - plus
    the evidence that the gate's own threshold was mis-scaled.

    Returns a per-reason roll-up AND the newest few in full, because the counts
    say whether to look and only the details say at what.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT reason, count(*), max(logged_at)
            FROM data_validation_log
            WHERE reviewed_at IS NULL
            GROUP BY reason
            ORDER BY count(*) DESC
            """
        )
        by_reason = [(r, int(n), at) for r, n, at in cur.fetchall()]
        cur.execute(
            """
            SELECT logged_at, provider, coalesce(event_key, ''), coalesce(detail, '')
            FROM data_validation_log
            WHERE reviewed_at IS NULL
            ORDER BY logged_at DESC
            LIMIT %s
            """,
            (limit,),
        )
        newest = list(cur.fetchall())
    return by_reason, newest


def log_validation_issues(
    conn: psycopg.Connection, issues: Iterable[ValidationIssue], *, league_key: str | None = None
) -> int:
    rows = list(issues)
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO data_validation_log (provider, league_key, event_key, reason,
                                             observed, detail)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    i.provider, league_key, i.event_key, str(i.reason),
                    json.dumps(i.observed) if i.observed is not None else None,
                    i.detail,
                )
                for i in rows
            ],
        )
    return len(rows)


def store_raw_payload(
    conn: psycopg.Connection,
    *,
    provider: str,
    endpoint: str,
    payload: Any,
    league_key: str | None = None,
    http_status: int | None = None,
) -> None:
    """Section 3: keep the raw response so a parser bug is recoverable and
    point-in-time state stays reconstructable."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO raw_payloads (provider, endpoint, league_key, http_status, payload)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (provider, endpoint, league_key, http_status, json.dumps(payload)),
        )


def record_run(
    conn: psycopg.Connection,
    *,
    provider: str,
    outcome: str,
    trigger_reason: str = "scheduled",
    league_key: str | None = None,
    quotes_written: int = 0,
    quota_remaining: int | None = None,
    detail: str | None = None,
    started_at: datetime | None = None,
) -> None:
    """Section 22 health indicator. `outcome` is constrained by the schema to
    success/failed/skipped, so a failed run cannot masquerade as a quiet one."""
    if outcome not in ("success", "failed", "skipped"):
        raise ValueError(f"outcome must be success/failed/skipped, got {outcome!r}")
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingestion_runs (started_at, finished_at, provider, league_key,
                                        trigger_reason, outcome, quotes_written,
                                        quota_remaining, detail)
            VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                started_at or datetime.now(UTC), provider, league_key,
                trigger_reason, outcome, quotes_written, quota_remaining, detail,
            ),
        )


def last_successful_tick(conn: psycopg.Connection, provider: str | None = None) -> datetime | None:
    """Powers the Section 22 dashboard health indicator: "maximal unattended
    learning only works if I can tell when it is actually not running"."""
    with conn.cursor() as cur:
        if provider:
            cur.execute(
                "SELECT max(finished_at) FROM ingestion_runs "
                "WHERE outcome='success' AND provider=%s",
                (provider,),
            )
        else:
            cur.execute("SELECT max(finished_at) FROM ingestion_runs WHERE outcome='success'")
        row = cur.fetchone()
    return row[0] if row else None


def upsert_match_results(
    conn: psycopg.Connection, results: Iterable[MatchResult], *, source_file: str | None = None
) -> int:
    """Upsert, not append. A published archive corrects itself — a score entered
    wrong and fixed a week later is a correction to a fact, not a rewrite of
    something we observed, so these are not under the append-only trigger."""
    rows = list(results)
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO match_results (event_key, league_key, home_team, away_team,
                                       kickoff, kickoff_is_exact,
                                       home_goals, away_goals, ht_home_goals, ht_away_goals,
                                       result, stats, provider, source_file)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_key) DO UPDATE
                SET home_team     = EXCLUDED.home_team,
                    away_team     = EXCLUDED.away_team,
                    home_goals    = EXCLUDED.home_goals,
                    away_goals    = EXCLUDED.away_goals,
                    ht_home_goals = EXCLUDED.ht_home_goals,
                    ht_away_goals = EXCLUDED.ht_away_goals,
                    result        = EXCLUDED.result,
                    stats         = EXCLUDED.stats,
                    recorded_at   = now()
            """,
            [
                (
                    r.event_key, r.league_key, r.home_team, r.away_team,
                    r.kickoff, r.kickoff_is_exact,
                    r.home_goals, r.away_goals, r.ht_home_goals, r.ht_away_goals,
                    r.result, json.dumps(r.stats), r.provenance.provider, source_file,
                )
                for r in rows
            ],
        )
    return len(rows)


_HISTORICAL_COLUMNS = (
    "event_key, bookmaker_key, market_key, outcome_name, point, open_odds, close_odds, "
    "provider, source_file"
)
_HISTORICAL_PLACEHOLDER = "(" + ", ".join(["%s"] * 9) + ")"


def upsert_historical_odds(
    conn: psycopg.Connection, odds: Iterable[HistoricalOdds], *, source_file: str | None = None
) -> int:
    """A season backfill is ~16k rows for one league, so this batches for the
    same reason insert_quotes does: a round trip per row is unusable."""
    rows = list(odds)
    if not rows:
        return 0
    with conn.cursor() as cur:
        for start in range(0, len(rows), _INSERT_CHUNK):
            chunk = rows[start : start + _INSERT_CHUNK]
            values_sql = ", ".join([_HISTORICAL_PLACEHOLDER] * len(chunk))
            params: list[Any] = []
            for o in chunk:
                params.extend(
                    (
                        o.event_key, o.bookmaker_key, o.market_key, o.outcome_name,
                        o.point, o.open_odds, o.close_odds, o.provenance.provider,
                        source_file,
                    )
                )
            cur.execute(
                f"INSERT INTO historical_odds ({_HISTORICAL_COLUMNS}) VALUES {values_sql} "
                "ON CONFLICT (event_key, bookmaker_key, market_key, outcome_name, point) "
                "DO UPDATE SET open_odds = EXCLUDED.open_odds, "
                "close_odds = EXCLUDED.close_odds, recorded_at = now()",
                params,
            )
    return len(rows)


def load_training_matches(
    conn: psycopg.Connection,
    league_key: str,
    *,
    # Not a bare "h2h": the same identifier is defined in `features` and used
    # by the archive connector, and a literal here agrees with them only by
    # coincidence.
    market_key: str = MATCH_ODDS,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[str, dict[str, float | None]]]]]:
    """Read the historical archive into the shape the feature store expects.

    Every book is returned, keyed event -> bookmaker -> outcome -> open/close,
    rather than one chosen line. Section 8 wants cross-bookmaker consensus and
    outlier pricing as features, and both need the spread across books; picking
    a single book here would throw that away before the feature store sees it.

    **For a market whose line is per fixture, one line has to be chosen, and it
    is the OPENING one.** The archive stores a handicap's open and close as
    separate rows when the line moves between them, so flattening by outcome
    name would let a closing price at -2.25 overwrite an opening price at -2 and
    hand the feature store two different questions under one name. Measured
    across 25,334 archive handicap events: **no event has two books quoting
    different lines at the same moment** - the line is a property of the fixture
    and the clock, not of the book - and the line moves open-to-close on 8,795
    of them. Rows at any other line are dropped, so an event whose line moved
    has no closing price here at all. That is the honest reading: there was no
    closing price *for the market that opened*, and `closing_prob_*` says None
    rather than quoting a neighbouring market's.

    The chosen line is returned on each match as `point`, because it is what
    settles the bet and the feature store cannot label the row without it.
    """
    definition = MARKETS.get(market_key)
    per_fixture = definition is not None and definition.line_is_per_fixture

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT event_key, league_key, kickoff, home_team, away_team,
                   home_goals, away_goals
            FROM match_results
            WHERE league_key = %s
            ORDER BY kickoff, event_key
            """,
            (league_key,),
        )
        columns = [d.name for d in cur.description]
        matches = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]

        opening_line: dict[str, float] = {}
        if per_fixture:
            cur.execute(
                """
                SELECT o.event_key, min(o.point)
                FROM historical_odds o
                JOIN match_results r USING (event_key)
                WHERE r.league_key = %s AND o.market_key = %s
                  AND o.open_odds IS NOT NULL AND o.point IS NOT NULL
                GROUP BY o.event_key
                HAVING count(DISTINCT o.point) = 1
                -- `min` is safe only because an event has exactly ONE line
                -- carrying an opening price: the archive stores a moved line
                -- as a separate row whose open_odds is NULL, so the filter
                -- above already leaves a set of size one. Verified across all
                -- nine leagues, 25,450 handicap events, zero ambiguous.
                --
                -- Nothing enforced that, and `min` is the smallest line rather
                -- than the opening one - so a second opening row would pick a
                -- line the bet was never struck at and mislabel every training
                -- row for that fixture, silently and plausibly. This makes the
                -- ambiguous case a DROPPED event instead: no line, so the
                -- filter below discards its rows, which is Section 2's rule
                -- that insufficient data is never quietly proxied. It costs
                -- nothing today because the count is zero.
                """,
                (league_key, market_key),
            )
            opening_line = {event: float(point) for event, point in cur.fetchall()}
            for match in matches:
                match["point"] = opening_line.get(match["event_key"])

        cur.execute(
            """
            SELECT o.event_key, o.bookmaker_key, o.outcome_name, o.point,
                   o.open_odds, o.close_odds
            FROM historical_odds o
            JOIN match_results r USING (event_key)
            WHERE r.league_key = %s AND o.market_key = %s
            """,
            (league_key, market_key),
        )
        odds: dict[str, dict[str, dict[str, dict[str, float | None]]]] = {}
        for event_key, book, outcome, point, open_odds, close_odds in cur.fetchall():
            if per_fixture and (
                event_key not in opening_line
                or point is None
                or float(point) != opening_line[event_key]
            ):
                continue
            odds.setdefault(event_key, {}).setdefault(book, {})[outcome] = {
                "open": open_odds,
                "close": close_odds,
            }

    return matches, odds


# --------------------------------------------------------------------------
# Live board and lifecycle ledger (Sections 11, 12)
# --------------------------------------------------------------------------


def load_upcoming_fixtures(
    conn: psycopg.Connection, league_key: str, *, within_hours: int = 72
) -> list[dict[str, Any]]:
    """Fixtures that have not kicked off yet, nearest first.

    Bounded by a horizon rather than open-ended: a price quoted three weeks out
    is real, but the feature the model learned was an opening price days before
    kickoff, and the further from that the live board sits the less the learned
    coefficient means. The horizon makes that judgement visible and adjustable
    instead of implicit.

    Postponed and abandoned fixtures are excluded here rather than filtered
    downstream — a prediction on a match that will not be played is not a
    prediction that later voids, it is one that should never have been made.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT event_key, league_key, home_team, away_team, commence_time
            FROM events
            WHERE league_key = %s
              AND status = 'scheduled'
              AND commence_time > now()
              AND commence_time < now() + make_interval(hours => %s)
            ORDER BY commence_time, event_key
            """,
            (league_key, within_hours),
        )
        columns = [d.name for d in cur.description]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def latest_quote_rows(
    conn: psycopg.Connection, event_key: str, *, max_age_minutes: int = 360
) -> list[tuple[str, str, str, float | None, float, datetime]]:
    """The most recent tick per book/market/outcome/line for one event.

    Rows come back in the shape `canonical.board_from_rows` consumes.

    `max_age_minutes` is not decoration. odds_quotes is append-only, so a book
    that stopped quoting leaves its last price sitting there forever, and
    without an age bound a stale line looks exactly like a live one — the most
    dangerous shape of bad data, because it is a real price that was true once.
    A book whose latest tick is older than this is treated as not currently
    quoting, which is what it is.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (bookmaker_key, market_key, outcome_name, point)
                   bookmaker_key, market_key, outcome_name, point,
                   decimal_odds, observed_at
            FROM odds_quotes
            WHERE event_key = %s
              AND observed_at > now() - make_interval(mins => %s)
            ORDER BY bookmaker_key, market_key, outcome_name, point, observed_at DESC
            """,
            (event_key, max_age_minutes),
        )
        return cur.fetchall()


def insert_prediction(
    conn: psycopg.Connection,
    *,
    event_key: str,
    league_key: str,
    market_key: str,
    outcome_name: str,
    model_version: str,
    phase: str,
    probability: float,
    odds_at_prediction: float,
    bookmaker_key: str,
    stake: float = 0.0,
    # The de-vigged cross-book consensus at the same moment. None means it was
    # not available, which stays None rather than becoming a reconstructed
    # number - see the column comment in schema.sql.
    market_probability: float | None = None,
    # True when a club in this fixture had too little history for the model's
    # non-price features, so they were imputed. None is "not recorded", which
    # is not "had history" - see the column comment in schema.sql.
    insufficient_history: bool | None = None,
    idempotency_key: str,
    predicted_at: datetime | None = None,
) -> int | None:
    """Append one prediction. Returns its id, or None if it already existed.

    None is a useful answer rather than a failure: a re-run of the same tick
    must not log the same prediction twice, and the caller needs to know it was
    a repeat so a scheduler loop cannot report progress it did not make
    (Section 22 idempotency).

    **The uniqueness test is `WHERE NOT EXISTS`, not `ON CONFLICT`, and it has
    to be.** `predictions` is a hypertable partitioned on `predicted_at`, and
    TimescaleDB requires the partitioning column in every unique index — so the
    only unique constraint the table can carry is `(idempotency_key,
    predicted_at)`, which with a `now()` timestamp can never collide. The key
    was written, indexed, and completely inert: three runs of an unchanged board
    logged 15 rows for 9 distinct keys. Left alone that inflates the Phase A
    exit count, which is 200 resolved predictions, so the clock would be
    satisfied by how often the loop ran rather than by how much was observed —
    and in Phase B it would debit the bankroll for the same bet on every tick.

    `idempotency_key` is the leading column of that index, so the lookup uses
    it. ponytail: the check and the insert are one statement but not one lock —
    two concurrent writers could still both pass it. This is a single scheduled
    loop; if it ever runs concurrently, take an advisory lock on the key.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO predictions (predicted_at, event_key, league_key, market_key,
                                     outcome_name, model_version, phase,
                                     predicted_probability, odds_at_prediction,
                                     bookmaker_key, stake, market_probability,
                                     insufficient_history, idempotency_key)
            SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM predictions WHERE idempotency_key = %s
            )
            RETURNING id
            """,
            (
                predicted_at or datetime.now(UTC), event_key, league_key, market_key,
                outcome_name, model_version, phase, probability, odds_at_prediction,
                bookmaker_key, stake, market_probability, insufficient_history,
                idempotency_key, idempotency_key,
            ),
        )
        row = cur.fetchone()
    return row[0] if row else None


def open_predictions(
    conn: psycopg.Connection, league_key: str, *, market_key: str | None = None
) -> list[dict[str, Any]]:
    """Predictions with no settlement yet, joined to a result if one exists.

    The LEFT JOIN to match_results is what makes "settleable" distinguishable
    from "still open": a NULL result means the match has not been played, or has
    been played and the archive has not published it yet. Both are "wait", and
    neither is "void".
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT p.id, p.predicted_at, p.event_key, p.league_key, p.market_key,
                   p.outcome_name, p.predicted_probability, p.odds_at_prediction,
                   p.bookmaker_key, p.market_probability, p.insufficient_history,
                   p.stake, p.phase, r.home_goals, r.away_goals, e.status,
                   -- Kickoff, because this query serves two questions and
                   -- only one of them is settlement. "Unsettled" correctly
                   -- includes a match played an hour ago; "bettable" does
                   -- not, and `picks_from_open` needs to tell them apart.
                   e.commence_time,
                   -- The team names, for the same reason one step further on:
                   -- an alias applied after a prediction was logged gives the
                   -- fixture a new event_key, and the old rows stay open under
                   -- the old one. Ranking on the stored key then offers one
                   -- match several times under several identities. These let
                   -- the ranking rebuild the key the fixture has today.
                   e.home_team, e.away_team
            FROM predictions p
            LEFT JOIN settlements s ON s.prediction_id = p.id
            LEFT JOIN match_results r ON r.event_key = p.event_key
            -- The fixture's status, because a match that will never be played
            -- settles as void rather than waiting for a score that is not
            -- coming (Section 12).
            LEFT JOIN events e ON e.event_key = p.event_key
            WHERE s.prediction_id IS NULL
              AND p.league_key = %s
              AND (%s::text IS NULL OR p.market_key = %s)
            ORDER BY p.predicted_at
            """,
            (league_key, market_key, market_key),
        )
        columns = [d.name for d in cur.description]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def staked_selections(
    conn: psycopg.Connection, league_key: str, market_key: str, event_keys: list[str]
) -> set[tuple[str, str]]:
    """(event_key, outcome_name) pairs that already carry a stake."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT event_key, outcome_name FROM predictions
            WHERE league_key = %s AND market_key = %s AND stake > 0
              AND event_key = ANY(%s)
            """,
            (league_key, market_key, list(event_keys)),
        )
        return {(e, o) for e, o in cur.fetchall()}


def results_since(
    conn: psycopg.Connection, league_key: str, since: datetime
) -> list[dict[str, Any]]:
    """Every published score in a league from `since`, under whatever key it
    was filed. `settle` uses these to find a result its prediction's own key
    never joined to - a stale alias, or a fixture that moved date."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT home_team, away_team, kickoff, home_goals, away_goals
            FROM match_results
            WHERE league_key = %s AND kickoff >= %s
              AND home_goals IS NOT NULL AND away_goals IS NOT NULL
            """,
            (league_key, since),
        )
        columns = [d.name for d in cur.description]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def insert_settlement(
    conn: psycopg.Connection,
    *,
    prediction_id: int,
    result: str,
    returned: float,
    closing_odds: float | None = None,
) -> None:
    """Append a settlement. Never an UPDATE of the prediction it settles —
    Section 22 wants that trail unalterable, and a result is a new fact about
    the world rather than a correction to what was predicted."""
    if result not in ("won", "lost", "void"):
        raise ValueError(f"result must be won/lost/void, got {result!r}")
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO settlements (prediction_id, result, returned, closing_odds)
            VALUES (%s, %s, %s, %s)
            """,
            (prediction_id, result, returned, closing_odds),
        )


def record_bankroll_event(
    conn: psycopg.Connection,
    *,
    league_key: str,
    market_key: str,
    kind: str,
    delta: float,
    balance_after: float,
    prediction_id: int | None = None,
    detail: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO bankroll_events (league_key, market_key, kind, delta,
                                         balance_after, prediction_id, detail)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (league_key, market_key, kind, delta, balance_after, prediction_id, detail),
        )


def current_bankroll(
    conn: psycopg.Connection, league_key: str, market_key: str
) -> float | None:
    """The latest ledger balance, or None if this market has no ledger yet.

    None rather than the default starting bankroll, because "never opened" and
    "opened and currently sitting at its starting value" are different states
    and only one of them should cause an opening event to be written.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT balance_after FROM bankroll_events
            WHERE league_key = %s AND market_key = %s
            ORDER BY occurred_at DESC, id DESC LIMIT 1
            """,
            (league_key, market_key),
        )
        row = cur.fetchone()
    return float(row[0]) if row else None


def record_phase(
    conn: psycopg.Connection, *, league_key: str, market_key: str, phase: str, reason: str
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO market_phase (league_key, market_key, phase, reason)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (league_key, market_key, phase, reason),
        )


def current_phase(
    conn: psycopg.Connection, league_key: str, market_key: str
) -> tuple[str, datetime, str] | None:
    """Phase, when it was entered, and why. None means this market has never
    been observed at all — which is not Phase A, it is "not started"."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT phase, entered_at, reason FROM market_phase
            WHERE league_key = %s AND market_key = %s
            ORDER BY entered_at DESC LIMIT 1
            """,
            (league_key, market_key),
        )
        return cur.fetchone()


def settled_predictions(
    conn: psycopg.Connection, league_key: str, market_key: str
) -> list[dict[str, Any]]:
    """Every prediction that has a settlement, oldest first.

    Zero-stake Phase A rows come back alongside staked Phase B ones. That is
    the point of storing them in one table: calibration is measured over every
    prediction the model made, while ROI is measured only over the ones that
    carried a stake, and both read from the same log.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT p.predicted_at, p.event_key, p.market_key, p.outcome_name,
                   p.predicted_probability, p.market_probability,
                   p.odds_at_prediction, p.stake, p.phase, p.model_version,
                   s.result, s.returned, s.closing_odds
            FROM predictions p
            JOIN settlements s ON s.prediction_id = p.id
            WHERE p.league_key = %s AND p.market_key = %s
            ORDER BY p.predicted_at
            """,
            (league_key, market_key),
        )
        columns = [d.name for d in cur.description]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Section 10: champion/challenger registry and the overfit quarantine
# ---------------------------------------------------------------------------


def record_model_version(
    conn: psycopg.Connection,
    *,
    league_key: str,
    market_key: str,
    version: str,
    role: str,
    trained_rows: int,
    trained_through: datetime,
    spec: str,
    reason: str,
) -> None:
    """Append one model version. Append-only by trigger, like every audit table.

    `role` is constrained by the schema to champion/challenger/retired, so a
    typo cannot quietly create a fourth state that nothing queries for.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO model_versions (league_key, market_key, version, role,
                                        trained_rows, trained_through, spec, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (league_key, market_key, version, role, trained_rows,
             require_utc(trained_through, "trained_through"), spec, reason),
        )


def current_champion(
    conn: psycopg.Connection, league_key: str, market_key: str
) -> tuple[str, datetime, str] | None:
    """The version currently driving picks, when it was promoted, and why.

    None means no model has ever been promoted for this market — which is not
    the same as "the expanding-window default is champion". Nothing has been
    graded, and the caller needs to be able to tell those apart.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT version, recorded_at, reason FROM model_versions
            WHERE league_key = %s AND market_key = %s AND role = 'champion'
            ORDER BY recorded_at DESC LIMIT 1
            """,
            (league_key, market_key),
        )
        return cur.fetchone()


def record_overfit_suspect(
    conn: psycopg.Connection,
    *,
    league_key: str,
    market_key: str,
    challenger: str,
    champion: str,
    delta: float,
    ci_low: float,
    ci_high: float,
    train_validation_divergence: float | None,
    validation_rows: int,
    changed: str,
    attempt: int,
    outcome: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> None:
    """Quarantine a challenger that failed the Section 10 gate.

    An INSERT, never an UPDATE of a previous attempt: each attempt is graded
    against a different (larger) data window, so they are separate observations
    and collapsing them would destroy the record of how the evidence changed.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO overfit_suspects (
                league_key, market_key, challenger, champion, delta,
                ci_low, ci_high, train_validation_divergence, validation_rows,
                window_start, window_end, changed, attempt, outcome)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (league_key, market_key, challenger, champion, delta, ci_low, ci_high,
             train_validation_divergence, validation_rows, window_start, window_end,
             changed, attempt, outcome),
        )


def count_quarantines(
    conn: psycopg.Connection, league_key: str, market_key: str, changed: str
) -> int:
    """How many times this CHANGE has already been quarantined.

    Keyed on `changed` - "window: None -> 2800" - and not on the challenger's
    version string, because the version carries the size and end date of the
    training archive: `logreg-totals-roll2800-n7827-through20260524`. `cycle`
    backfills the current season on every tick, so both move, and the same
    proposal retrained tomorrow is a different string.

    That made retirement structurally unreachable. Section 10 retires a
    challenger after three consecutive failures and writes the decision down,
    "because a silent drop and a considered rejection are indistinguishable
    afterwards" - and the count reset to zero between any two archive
    refreshes, so `attempt` was permanently 1 and `retired` permanently False.
    Three failures would have had to happen between two backfills. A nightly
    retrain would have retried a dead idea forever, each run looking like its
    first.

    Counts quarantines only, not retirements: a retired change is a closed
    decision, and counting it would push the next distinct proposal straight
    past the threshold on its first attempt.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) FROM overfit_suspects
            WHERE league_key = %s AND market_key = %s AND changed = %s
              AND outcome = 'quarantined'
            """,
            (league_key, market_key, changed),
        )
        return int(cur.fetchone()[0])


def load_overfit_suspects(
    conn: psycopg.Connection,
    *,
    league_key: str | None = None,
    market_key: str | None = None,
) -> list[dict[str, Any]]:
    """The quarantine log, newest first, optionally narrowed to one market."""
    clauses, params = [], []
    if league_key:
        clauses.append("league_key = %s")
        params.append(league_key)
    if market_key:
        clauses.append("market_key = %s")
        params.append(market_key)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM overfit_suspects {where} ORDER BY logged_at DESC",
            tuple(params),
        )
        columns = [d.name for d in cur.description]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Section 11 autopilot toggle and the Section 22 watchdog's two clocks.
# ---------------------------------------------------------------------------


def set_autopilot(
    conn: psycopg.Connection, *, enabled: bool, reason: str, actor: str = "cli"
) -> None:
    """Flip the toggle. Append-only: this records a decision, it does not edit
    a setting."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO autopilot_log (enabled, reason, actor) VALUES (%s, %s, %s)",
            (enabled, reason, actor),
        )


def autopilot_state(
    conn: psycopg.Connection,
) -> tuple[bool, datetime, str] | None:
    """Current toggle state, when it was set, and why. None means the toggle
    has never been flipped — which is off, but off for a different reason than
    someone having turned it off, and the caller is allowed to say which."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT enabled, changed_at, reason FROM autopilot_log "
            "ORDER BY changed_at DESC LIMIT 1"
        )
        return cur.fetchone()


def last_tick(
    conn: psycopg.Connection, provider: str | None = None
) -> tuple[datetime, str] | None:
    """The most recent run of ANY outcome, and that outcome.

    Deliberately not `last_successful_tick`. That one answers "is work getting
    done"; this one answers "is the process alive at all". A service paused by
    the toggle keeps answering yes to the second and no to the first, and a
    dead service answers no to both — collapsing them into one clock makes a
    crash and a deliberate pause look identical, which is the single thing the
    watchdog exists to tell apart.
    """
    with conn.cursor() as cur:
        if provider:
            cur.execute(
                "SELECT finished_at, outcome FROM ingestion_runs "
                "WHERE provider = %s AND finished_at IS NOT NULL "
                "ORDER BY finished_at DESC LIMIT 1",
                (provider,),
            )
        else:
            cur.execute(
                "SELECT finished_at, outcome FROM ingestion_runs "
                "WHERE finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"
            )
        return cur.fetchone()
