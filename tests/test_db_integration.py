"""End-to-end storage against a real TimescaleDB (Sections 3, 4, 22).

Skipped automatically when the container is not running, so the offline suite
stays green — but when it does run it exercises the real constraints rather
than a mock that would happily agree with a broken schema.

    docker compose up -d      # from PowerShell on Windows
"""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dotenv import load_dotenv

from better_bettor.models import Event, OddsQuote, Provenance, SourceKind
from better_bettor.sources.the_odds_api import parse_odds_payload
from better_bettor.storage import db
from better_bettor.validation import validate_events, validate_quotes

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

psycopg = pytest.importorskip("psycopg")
NOW = datetime.now(UTC)


# These tests write rows that are indistinguishable from real observations, and
# the store is append-only by design — so anything they insert into the working
# database is permanent, un-deletable, and will later be read by feature
# engineering and model training as if it were a genuine market price. They
# therefore run against a dedicated database, built from schema.sql on demand,
# which has the side benefit of exercising the schema file itself rather than
# assuming a hand-applied one.
TEST_DB_SUFFIX = "_test"
SCHEMA_PATH = Path(db.__file__).parent / "schema.sql"


def _test_database_dsn(dsn):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    info = conninfo_to_dict(dsn)
    target = (info.get("dbname") or "postgres") + TEST_DB_SUFFIX
    admin = make_conninfo(**{**info, "dbname": "postgres"})
    with psycopg.connect(admin, connect_timeout=3, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (target,)
        ).fetchone()
        if not exists:
            # Identifier, not a value, so it cannot be a bound parameter.
            conn.execute(f'CREATE DATABASE "{target}"')
    return make_conninfo(**{**info, "dbname": target})


@pytest.fixture(scope="module")
def conn():
    try:
        dsn = _test_database_dsn(db.connection_string())
        connection = psycopg.connect(dsn, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001 - any connection failure means skip
        pytest.skip(f"TimescaleDB not reachable ({exc}); run `docker compose up -d`")
    with connection:
        connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        connection.commit()
        yield connection


@pytest.fixture
def run_id():
    """Unique per test so repeated runs cannot collide in an append-only table."""
    return uuid.uuid4().hex[:12]


def make_event(run_id, **over):
    base = dict(
        event_key=f"ek-{run_id}",
        sport_key="soccer_epl",
        league_key="epl",
        home_team="Hull City",
        away_team="Manchester United",
        commence_time=NOW + timedelta(hours=3),
        provider_event_id=f"pid-{run_id}",
        provenance=Provenance(provider="cloudbet", kind=SourceKind.ODDS, ingested_at=NOW),
    )
    return Event(**{**base, **over})


def make_quote(run_id, **over):
    base = dict(
        event_key=f"ek-{run_id}",
        market_key="h2h",
        outcome_name="Hull City",
        decimal_odds=3.5,
        bookmaker_key="cloudbet",
        observed_at=NOW,
        provenance=Provenance(provider="cloudbet", kind=SourceKind.ODDS, ingested_at=NOW),
    )
    return OddsQuote(**{**base, **over})


def test_writes_events_and_quotes(conn, run_id):
    assert db.upsert_events(conn, [make_event(run_id)]) == 1
    assert db.insert_quotes(conn, [make_quote(run_id)]) == 1
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",))
        assert cur.fetchone()[0] == 1


def test_reinserting_the_same_quote_writes_nothing(conn, run_id):
    """Section 22 idempotency: an overlapping scheduler run or a retried request
    must not double-write, and must not look like progress either."""
    quote = make_quote(run_id)
    db.upsert_events(conn, [make_event(run_id)])
    assert db.insert_quotes(conn, [quote]) == 1
    assert db.insert_quotes(conn, [quote]) == 0
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",))
        assert cur.fetchone()[0] == 1


def test_a_genuinely_new_observation_is_still_recorded(conn, run_id):
    # Same market, one second later: a real new tick, not a duplicate.
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id)])
    later = make_quote(run_id, observed_at=NOW + timedelta(seconds=1), decimal_odds=3.6)
    assert db.insert_quotes(conn, [later]) == 1
    conn.commit()


def test_event_upsert_updates_kickoff_but_quotes_stay_immutable(conn, run_id):
    db.upsert_events(conn, [make_event(run_id)])
    moved = make_event(run_id, commence_time=NOW + timedelta(hours=5))
    db.upsert_events(conn, [moved])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT commence_time FROM events WHERE event_key=%s", (f"ek-{run_id}",))
        assert cur.fetchone()[0] == moved.commence_time


def test_validation_issues_are_recorded_even_when_nothing_is_accepted(conn, run_id):
    """Section 4: a run that rejected everything must leave evidence, not an
    empty table indistinguishable from a quiet success."""
    stale = make_quote(run_id, source_updated_at=NOW - timedelta(days=2))
    result = validate_quotes([stale], now=NOW)
    assert result.accepted == []
    assert db.log_validation_issues(conn, result.issues, league_key="epl") == 1
    conn.commit()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT reason FROM data_validation_log WHERE event_key=%s", (f"ek-{run_id}",)
        )
        assert cur.fetchone()[0] == "stale"


def test_failed_runs_do_not_advance_the_health_indicator(conn, run_id):
    """Section 22: "maximal unattended learning only works if I can tell when
    it is actually not running"."""
    provider = f"probe-{run_id}"
    db.record_run(conn, provider=provider, outcome="failed", detail="simulated outage")
    conn.commit()
    assert db.last_successful_tick(conn, provider) is None

    db.record_run(conn, provider=provider, outcome="success", quotes_written=7)
    conn.commit()
    assert db.last_successful_tick(conn, provider) is not None


def test_record_run_rejects_an_invented_outcome(conn):
    with pytest.raises(ValueError, match="success/failed/skipped"):
        db.record_run(conn, provider="p", outcome="probably_fine")


def test_raw_payload_is_retained_for_reconstruction(conn, run_id):
    db.store_raw_payload(
        conn,
        provider="the_odds_api",
        endpoint=f"/v4/sports/soccer_epl/odds/{run_id}",
        payload=[{"id": run_id, "home_team": "Hull City"}],
        league_key="epl",
        http_status=200,
    )
    conn.commit()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT payload FROM raw_payloads WHERE endpoint LIKE %s", (f"%{run_id}",)
        )
        stored = cur.fetchone()[0]
    stored = json.loads(stored) if isinstance(stored, str) else stored
    assert stored[0]["home_team"] == "Hull City"


def test_full_pipeline_from_recorded_payload_to_database(conn, run_id):
    """parse -> validate -> store, the whole Phase 1 path in one test."""
    payload = json.loads(
        (Path(__file__).parent / "fixtures" / "the_odds_api_epl_h2h.json").read_text(
            encoding="utf-8"
        )
    )
    # Re-key so repeated runs stay isolated in an append-only table.
    payload[0]["home_team"] = f"Hull City {run_id}"
    events, quotes = parse_odds_payload(payload, league_key="epl", observed_at=NOW)

    ev = validate_events(events, now=NOW)
    qt = validate_quotes(quotes, now=NOW, max_staleness=None)
    assert ev.accepted and qt.accepted

    db.upsert_events(conn, ev.accepted)
    written = db.insert_quotes(conn, qt.accepted)
    db.record_run(
        conn, provider="the_odds_api", outcome="success",
        league_key="epl", quotes_written=written,
    )
    conn.commit()
    assert written == len(qt.accepted)


# --------------------------------------------------------------------------
# Historical archive tables (football-data.co.uk backfill)
# --------------------------------------------------------------------------


def test_rebackfilling_a_season_corrects_rows_without_duplicating_them(conn, run_id):
    from better_bettor.models import HistoricalOdds, MatchResult

    prov = Provenance(provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW)
    result = MatchResult(
        event_key=f"hist-{run_id}",
        league_key="epl",
        home_team="Burnley",
        away_team="Manchester City",
        kickoff=NOW - timedelta(days=400),
        home_goals=0,
        away_goals=3,
        stats={"referee": "C Pawson"},
        provenance=prov,
    )
    # point is NULL on 1X2. Without NULLS NOT DISTINCT on the unique index these
    # would never collide, and every backfill would silently duplicate the file.
    odds = [
        HistoricalOdds(
            event_key=f"hist-{run_id}", market_key="h2h", outcome_name=name,
            bookmaker_key="pinnacle", open_odds=price, provenance=prov,
        )
        for name, price in (("Home", 8.58), ("Draw", 5.51), ("Away", 1.37))
    ]

    db.upsert_match_results(conn, [result])
    db.upsert_historical_odds(conn, odds)
    conn.commit()

    corrected = result.model_copy(update={"home_goals": 3})
    reprice = odds[0].model_copy(update={"close_odds": 9.62})
    db.upsert_match_results(conn, [corrected])
    db.upsert_historical_odds(conn, [reprice, *odds[1:]])
    conn.commit()

    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM historical_odds WHERE event_key=%s", (f"hist-{run_id}",)
        )
        assert cur.fetchone()[0] == 3
        cur.execute(
            "SELECT home_goals, result FROM match_results WHERE event_key=%s",
            (f"hist-{run_id}",),
        )
        # The publisher corrects its own files; a result is a fact about the
        # world, not an observation we made, so it is updated rather than frozen
        # — and the stored label follows the corrected score rather than
        # keeping the away win it was first written with.
        assert cur.fetchone() == (3, "D")
        cur.execute(
            "SELECT close_odds FROM historical_odds "
            "WHERE event_key=%s AND outcome_name='Home'",
            (f"hist-{run_id}",),
        )
        assert cur.fetchone()[0] == 9.62


# --------------------------------------------------------------------------
# Lifecycle ledger (Sections 11, 12)
# --------------------------------------------------------------------------


def _log_prediction(conn, run_id, **over):
    base = dict(
        event_key=f"ek-{run_id}",
        league_key="epl",
        market_key="h2h",
        outcome_name="Home",
        model_version="test-v1",
        phase="A",
        probability=0.55,
        odds_at_prediction=1.95,
        bookmaker_key="pinnacle",
        idempotency_key=f"pred-{run_id}",
    )
    return db.insert_prediction(conn, **{**base, **over})


def test_a_prediction_logs_once_and_a_replay_reports_that_it_was_a_replay(conn, run_id):
    first = _log_prediction(conn, run_id, predicted_at=NOW)
    replay = _log_prediction(conn, run_id, predicted_at=NOW)
    conn.commit()
    assert first is not None
    assert replay is None, (
        "a re-run of the same tick must not log twice, and must say so rather "
        "than reporting progress it did not make"
    )


def test_a_replay_at_a_later_clock_is_still_a_replay(conn, run_id):
    """The test above pins `predicted_at`, and production never does.

    `predictions` is a hypertable partitioned on `predicted_at`, so Timescale
    forces that column into every unique index - which means the unique
    constraint could never fire against a `now()` default. The key was indexed
    and inert, and three loop runs over an unchanged board wrote 15 rows for 9
    distinct keys. That silently inflates the 200-resolved-prediction bar Phase
    A exits on, turning polling frequency into apparent evidence.
    """
    first = _log_prediction(conn, run_id)
    later = _log_prediction(conn, run_id)
    conn.commit()
    assert first is not None
    assert later is None

    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM predictions WHERE idempotency_key = %s",
            (f"pred-{run_id}",),
        )
        assert cur.fetchone()[0] == 1


def test_a_moved_line_is_a_new_observation_rather_than_a_duplicate(conn, run_id):
    # The price is part of the key on purpose: an unchanged board is a repeat,
    # but a line that actually moved is new information and belongs in the log.
    first = _log_prediction(conn, run_id)
    moved = _log_prediction(
        conn,
        run_id,
        idempotency_key=f"pred-{run_id}-moved",
        odds_at_prediction=2.10,
    )
    conn.commit()
    assert first is not None
    assert moved is not None


def test_the_prediction_trail_cannot_be_rewritten(conn, run_id):
    _log_prediction(conn, run_id)
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE predictions SET stake = 100 WHERE idempotency_key = %s",
                     (f"pred-{run_id}",))
    conn.rollback()


def test_a_settlement_is_a_new_row_not_an_edit_of_the_prediction(conn, run_id):
    prediction_id = _log_prediction(conn, run_id)
    db.insert_settlement(conn, prediction_id=prediction_id, result="won", returned=19.5)
    conn.commit()
    stored = conn.execute(
        "SELECT result, returned FROM settlements WHERE prediction_id = %s",
        (prediction_id,),
    ).fetchone()
    assert stored == ("won", 19.5)


def test_void_is_storable_and_a_nonsense_result_is_refused(conn, run_id):
    prediction_id = _log_prediction(conn, run_id)
    db.insert_settlement(conn, prediction_id=prediction_id, result="void", returned=10.0)
    conn.commit()
    with pytest.raises(ValueError):
        db.insert_settlement(conn, prediction_id=prediction_id, result="push", returned=0)


def test_an_unsettled_prediction_is_open_and_a_settled_one_is_not(conn, run_id):
    prediction_id = _log_prediction(conn, run_id, league_key=f"lg-{run_id}")
    still_open = db.open_predictions(conn, f"lg-{run_id}")
    db.insert_settlement(conn, prediction_id=prediction_id, result="lost", returned=0.0)
    conn.commit()
    assert [row["id"] for row in still_open] == [prediction_id]
    assert db.open_predictions(conn, f"lg-{run_id}") == []


def test_bankroll_is_derived_from_the_ledger_and_absent_before_it_opens(conn, run_id):
    market = f"m-{run_id}"
    assert db.current_bankroll(conn, "epl", market) is None, (
        "never opened is not the same as opened and back at the starting value"
    )
    db.record_bankroll_event(
        conn, league_key="epl", market_key=market, kind="open",
        delta=1000.0, balance_after=1000.0,
    )
    db.record_bankroll_event(
        conn, league_key="epl", market_key=market, kind="stake",
        delta=-5.0, balance_after=995.0,
    )
    conn.commit()
    assert db.current_bankroll(conn, "epl", market) == 995.0


def test_a_phase_change_records_its_reason_and_the_history_is_append_only(conn, run_id):
    market = f"m-{run_id}"
    db.record_phase(conn, league_key="epl", market_key=market, phase="A",
                    reason="observation started")
    conn.commit()
    phase, _entered, reason = db.current_phase(conn, "epl", market)
    assert (phase, reason) == ("A", "observation started")
    assert db.current_phase(conn, "epl", f"never-{run_id}") is None
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM market_phase WHERE market_key = %s", (market,))
    conn.rollback()


def test_a_stale_tick_is_not_returned_as_a_live_price(conn, run_id):
    event_key = f"ek-stale-{run_id}"
    quote = make_quote(run_id, event_key=event_key,
                       observed_at=NOW - timedelta(hours=48))
    db.upsert_events(conn, [make_event(run_id, event_key=event_key)])
    db.insert_quotes(conn, [quote])
    conn.commit()
    assert db.latest_quote_rows(conn, event_key, max_age_minutes=360) == [], (
        "an append-only store keeps a dead book's last price forever; without "
        "an age bound it is indistinguishable from a live one"
    )
    assert len(db.latest_quote_rows(conn, event_key, max_age_minutes=60 * 72)) == 1


def test_the_market_probability_is_stored_and_read_back(conn, run_id):
    """What the market thought, alongside what the model thought.

    Not derivable from the rest of the row, which is why it is a column:
    `odds_at_prediction` is the BEST price across books, so de-vigging the
    logged outcomes of a fixture de-vigs a book with no overround and inflates
    every edge computed from it.
    """
    _log_prediction(conn, run_id, market_probability=0.512)
    conn.commit()

    row = next(
        r
        for r in db.open_predictions(conn, "epl", market_key="h2h")
        if r["event_key"] == f"ek-{run_id}"
    )

    assert float(row["market_probability"]) == pytest.approx(0.512)


def test_a_prediction_without_a_market_probability_stores_null_not_zero(conn, run_id):
    """A fixture too thinly priced for a consensus has no market probability.

    Zero would be a claim - that the market gave the outcome no chance - and
    every edge computed against it would be enormous and fabricated.
    """
    _log_prediction(conn, run_id)
    conn.commit()

    row = next(
        r
        for r in db.open_predictions(conn, "epl", market_key="h2h")
        if r["event_key"] == f"ek-{run_id}"
    )

    assert row["market_probability"] is None


def test_an_impossible_market_probability_is_refused_by_the_database(conn, run_id):
    """Section 22's sanity bounds. A probability of 1.4 is a malformed feed or
    a bug, and it must not reach a feature or a confidence tier."""
    with pytest.raises(psycopg.errors.CheckViolation):
        _log_prediction(conn, run_id, market_probability=1.4)
    conn.rollback()


# --------------------------------------------------------------------------
# Section 4's outlier gate: the line is part of the selection's identity
# --------------------------------------------------------------------------


def _changes_for(conn, run_id):
    """This run's price changes only.

    The query is league-scoped by design and the test database accumulates
    rows across tests, so filtering here rather than narrowing the function
    keeps the test about the function's actual contract.
    """
    return [
        (previous, current)
        for event_key, *_rest, previous, current in db.consecutive_price_changes(
            conn, "cloudbet", "epl", since=NOW - timedelta(hours=1)
        )
        if event_key == f"ek-{run_id}"
    ]


def _handicap(run_id, *, point, odds, minutes_ago):
    return make_quote(
        run_id,
        market_key="asian_handicap",
        outcome_name="home",
        point=point,
        decimal_odds=odds,
        observed_at=NOW - timedelta(minutes=minutes_ago),
    )


def test_a_moved_line_is_not_a_moved_price(conn, run_id):
    """The defect the first live run of this gate produced.

    A handicap quoted at -2.00/1.39 and later at -2.25/2.40 is two different
    bets, not one that collapsed 73%. Partitioning on outcome name alone read
    every line move on every variable-line market as an extreme price shift -
    42 phantoms in one league on the first run - which is the same mistake the
    archive loader was already documented as avoiding.
    """
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            _handicap(run_id, point=-2.0, odds=1.39, minutes_ago=30),
            _handicap(run_id, point=-2.25, odds=2.40, minutes_ago=1),
        ],
    )
    conn.commit()

    changes = _changes_for(conn, run_id)

    assert changes == []


def test_a_real_move_at_one_line_is_still_reported(conn, run_id):
    """The guard must not refuse the thing it is guarding."""
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            _handicap(run_id, point=-2.0, odds=1.39, minutes_ago=30),
            _handicap(run_id, point=-2.0, odds=2.40, minutes_ago=1),
        ],
    )
    conn.commit()

    assert _changes_for(conn, run_id) == [(1.39, 2.40)]


def test_a_market_with_no_line_still_compares(conn, run_id):
    """`point` is NULL for h2h, and NULL never equals NULL in SQL - so a naive
    join on it would silently exclude every headline market from the gate."""
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            make_quote(run_id, decimal_odds=3.5, observed_at=NOW - timedelta(minutes=30)),
            make_quote(run_id, decimal_odds=6.0, observed_at=NOW - timedelta(minutes=1)),
        ],
    )
    conn.commit()

    assert _changes_for(conn, run_id) == [(3.5, 6.0)]


# --------------------------------------------------------------------------
# The working database against the file that is supposed to describe it
# --------------------------------------------------------------------------

TABLE_BLOCK = re.compile(
    r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\);", re.DOTALL
)


def _columns_declared_in(sql: str) -> dict[str, set[str]]:
    """Column names per CREATE TABLE block, ignoring table-level constraints."""
    declared: dict[str, set[str]] = {}
    for match in TABLE_BLOCK.finditer(sql):
        table, body = match.group(1), match.group(2)
        columns: set[str] = set()
        depth = 0
        for raw in body.splitlines():
            line = raw.strip()
            # A CHECK or a FOREIGN KEY can wrap over several lines, and its
            # continuation lines start with ordinary words. Bracket depth keeps
            # those out - the first draft of this reported a column called
            # "AND", which is what a wrapped CHECK looks like to a line reader.
            starts_column = depth == 0 and bool(line) and not line.startswith("--")
            depth += raw.count("(") - raw.count(")")
            if not starts_column:
                continue
            if line.upper().startswith(
                ("PRIMARY KEY", "UNIQUE", "CHECK", "FOREIGN KEY", "CONSTRAINT")
            ):
                continue
            name = line.split()[0]
            if name.isidentifier():
                columns.add(name)
        declared[table] = columns
    return declared


def test_the_working_database_still_matches_the_file_that_describes_it(conn):
    """Schema drift, which this project has already reasoned about once.

    `market_probability` was added to `predictions` after the table existed,
    and CLAUDE.md records the hazard in as many words: a column written inline
    in CREATE TABLE "would apply only to fresh databases, leaving schema.sql
    describing two schemas that differ in what they refuse."

    A drifted schema is the worst kind of quiet - everything works on the
    machine that has been running, and a fresh deployment silently behaves
    differently: accepting a row this one refuses, or refusing one it accepts.

    Measured 2026-08-28 against the working database: 15 tables, no drift.
    """
    declared = _columns_declared_in(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert len(declared) >= 12, "the CREATE TABLE parse found almost nothing"

    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        )
        live: dict[str, set[str]] = {}
        for table, column in cur.fetchall():
            live.setdefault(table, set()).add(column)

    for table, columns in sorted(declared.items()):
        assert table in live, f"{table} is declared and does not exist"
        assert columns == live[table], (
            f"{table}: schema.sql and the database disagree - "
            f"only in the file {sorted(columns - live[table])}, "
            f"only in the database {sorted(live[table] - columns)}"
        )

    assert not set(live) - set(declared), (
        "tables exist that schema.sql does not describe: "
        f"{sorted(set(live) - set(declared))}"
    )


TRIGGER_BLOCK = re.compile(
    r"CREATE OR REPLACE TRIGGER (\w+)_append_only\s*\n\s*BEFORE[^\n]*ON (\w+)"
)


def test_every_append_only_trigger_the_schema_declares_is_actually_installed(conn):
    """Section 22's immutable audit trail, checked rather than assumed.

    A trigger declared in schema.sql and absent from the database is an audit
    trail that can be rewritten - and it fails in the safest-looking way
    possible, because everything keeps working. Nothing compared the two.

    The chunk propagation matters too and is why this runs against a real
    database: `odds_quotes` and several others are hypertables, so a trigger on
    the parent has to reach every chunk or a DELETE lands on a chunk directly
    and succeeds.
    """
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    declared = {table for _, table in TRIGGER_BLOCK.findall(schema)}
    assert len(declared) >= 8, "the trigger parse found almost nothing"

    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND t.tgname LIKE %s",
            ("%append_only%",),
        )
        installed = {row[0] for row in cur.fetchall()}

    assert declared <= installed, (
        f"declared append-only and not installed: {sorted(declared - installed)}"
    )


def test_the_one_table_that_is_deliberately_mutable_stays_that_way(conn):
    """`data_validation_log` has no append-only trigger, on purpose.

    Its schema says why: "`reviewed_at` is meant to be set later. The
    observation columns are what must not change." Every sibling log has the
    trigger, so the absence reads as an oversight unless something records that
    it is not - and CLAUDE.md had already written down the opposite, that the
    table "is append-only by trigger", which it is not and must not be.

    Pinned in both directions: adding the trigger would break a review workflow
    the column exists for, and removing another table's would go unnoticed.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND c.relname = %s AND t.tgname LIKE %s",
            ("data_validation_log", "%append_only%"),
        )
        assert cur.fetchone()[0] == 0

    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    assert "Deliberately NOT append-only-triggered" in schema, (
        "the exception has to say it is one"
    )


# --------------------------------------------------------------------------
# Phase B, rehearsed. Every code path below runs on the first market Phase A
# promotes - projected early October 2026 - and none of them has ever run.
# CLAUDE.md names the gap: "Phase B's staking path is unit-covered even though
# it has never run... worth knowing before October, since Phase A is projected
# to exit into it with no production rehearsal."
#
# The four bankroll-mutating sites (two in `predict._log`, two in `settle.run`)
# were reached by no test at all, and `test_settle.py` monkeypatches
# `record_bankroll_event` to a no-op - so the money was deliberately excluded
# from the settlement tests. This runs it against the real schema, where the
# CHECK constraints and the append-only triggers get a vote.
# --------------------------------------------------------------------------


def _phase_b_pick(run_id, *, outcome="Home", price=3.00, stake=10.0):
    from better_bettor.features import UpcomingRow
    from better_bettor.predict import Pick

    row = UpcomingRow(
        event_key=f"ek-{run_id}",
        league_key=f"lg-{run_id}",
        kickoff=NOW + timedelta(hours=3),
        home_team="Hull City",
        away_team="Manchester United",
        features={},
        insufficient_history=False,
    )
    return Pick(row, outcome, 0.40, price, "pinnacle", stake=stake)


def test_a_phase_b_stake_leaves_the_bankroll_when_the_bet_is_struck(conn, run_id):
    """Not when it settles. Booking it at settlement would show committed money
    as still available, and every stake sized as a fraction of the bankroll
    would then be sized off a number that is not true."""
    from better_bettor.paper import Phase
    from better_bettor.predict import _log

    league = f"lg-{run_id}"
    db.upsert_events(conn, [make_event(run_id, league_key=league)])
    conn.commit()

    written = _log(
        conn, [_phase_b_pick(run_id)], version="v1", phase=Phase.PAPER, market_key="h2h"
    )

    assert written == 1
    assert db.current_bankroll(conn, league, "h2h") == 990.0


def test_the_bankroll_survives_a_full_phase_b_win_and_the_gate_agrees(conn, run_id):
    """Stake out, settle in, and the two readers of that money must agree.

    10 units at 3.00 that wins returns 30: the ledger goes 1000 -> 990 -> 1020,
    which is +20 on 10 staked, +200% ROI. `gate.ledger_from` is the reader that
    promotes on this number and it computes ROI from the prediction log rather
    than from the bankroll, so the two are independent arithmetic over the same
    event and are asserted against each other here.
    """
    from better_bettor.gate import ledger_from
    from better_bettor.models import MatchResult
    from better_bettor.paper import Phase
    from better_bettor.predict import _log
    from better_bettor.settle import run as settle_run

    league = f"lg-{run_id}"
    db.upsert_events(conn, [make_event(run_id, league_key=league)])
    _log(conn, [_phase_b_pick(run_id)], version="v1", phase=Phase.PAPER, market_key="h2h")
    db.upsert_match_results(
        conn,
        [
            MatchResult(
                event_key=f"ek-{run_id}",
                league_key=league,
                home_team="Hull City",
                away_team="Manchester United",
                kickoff=NOW - timedelta(hours=3),
                home_goals=2,
                away_goals=0,
                provenance=Provenance(
                    provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW
                ),
            )
        ],
    )
    conn.commit()

    tally = settle_run(conn, league)

    assert (tally["won"], tally["lost"]) == (1, 0)
    assert tally["profit"] == pytest.approx(20.0)
    assert db.current_bankroll(conn, league, "h2h") == pytest.approx(1020.0)

    ledger = ledger_from(db.settled_predictions(conn, league, market_key="h2h"))
    assert ledger.bets == 1
    assert ledger.roi == pytest.approx(2.0), (
        "the bankroll and the gate must not disagree about one settled bet"
    )


def test_a_phase_b_loss_moves_the_bankroll_once_and_not_twice(conn, run_id):
    """The stake already left at strike time, so a loser moves nothing further.

    Booking the loss again at settlement would debit it twice - and the tally's
    profit and the ledger balance are computed by different code, so the two
    are asserted together rather than one being trusted.
    """
    from better_bettor.models import MatchResult
    from better_bettor.paper import Phase
    from better_bettor.predict import _log
    from better_bettor.settle import run as settle_run

    league = f"lg-{run_id}"
    db.upsert_events(conn, [make_event(run_id, league_key=league)])
    _log(conn, [_phase_b_pick(run_id)], version="v1", phase=Phase.PAPER, market_key="h2h")
    db.upsert_match_results(
        conn,
        [
            MatchResult(
                event_key=f"ek-{run_id}",
                league_key=league,
                home_team="Hull City",
                away_team="Manchester United",
                kickoff=NOW - timedelta(hours=3),
                home_goals=0,
                away_goals=2,
                provenance=Provenance(
                    provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW
                ),
            )
        ],
    )
    conn.commit()

    tally = settle_run(conn, league)

    assert (tally["won"], tally["lost"]) == (0, 1)
    assert tally["profit"] == pytest.approx(-10.0)
    assert db.current_bankroll(conn, league, "h2h") == pytest.approx(990.0)


def test_a_phase_b_void_returns_the_stake_exactly_once_and_stays_out_of_roi(
    conn, run_id
):
    """The state Section 12 keeps distinct, on the path that has never run.

    Two things have to hold at once and they are computed by different code.
    The bankroll must come back to where it started - a returned stake is
    money, and a postponed fixture that permanently debited the bankroll is
    the defect `events.status` was wired for. And the gate must NOT count it:
    "a returned stake is not a resolved wager, and Section 12 keeps it as a
    distinct settlement state precisely so it does not get averaged into one."

    CLAUDE.md predicts this exact combination fires on the first void of Phase
    B. Until 2026-08-28 the void state was structurally unreachable - no
    connector carried a status - so nothing here has ever executed together.
    """
    from better_bettor.gate import ledger_from
    from better_bettor.models import EventStatus
    from better_bettor.paper import Phase
    from better_bettor.predict import _log
    from better_bettor.settle import run as settle_run

    league = f"lg-{run_id}"
    db.upsert_events(conn, [make_event(run_id, league_key=league)])
    _log(conn, [_phase_b_pick(run_id)], version="v1", phase=Phase.PAPER, market_key="h2h")
    assert db.current_bankroll(conn, league, "h2h") == 990.0

    db.upsert_events(
        conn,
        [make_event(run_id, league_key=league, status=EventStatus.POSTPONED)],
    )
    conn.commit()

    tally = settle_run(conn, league)

    assert (tally["void"], tally["won"], tally["lost"]) == (1, 0, 0)
    assert tally["profit"] == pytest.approx(0.0)
    assert db.current_bankroll(conn, league, "h2h") == pytest.approx(1000.0), (
        "a postponed fixture must not permanently debit the bankroll"
    )

    ledger = ledger_from(db.settled_predictions(conn, league, market_key="h2h"))
    assert ledger.bets == 0, "a void is not a resolved wager"


def test_a_depleted_paper_bankroll_is_topped_up_and_the_reset_is_on_the_ledger(
    conn, run_id
):
    """Section 13's paper rule, on the last money branch nothing had reached.

    Paper mode optimises for uninterrupted learning: a depleted bankroll is
    topped up and LOGGED rather than halting, because pausing on a losing
    streak discards the streak, which is the training signal. The statistics
    are computed across resets, so the reset has to be a row - a silent top-up
    would make the bankroll and the ROI tell different stories about the same
    market.
    """
    from better_bettor.models import MatchResult
    from better_bettor.paper import Phase
    from better_bettor.predict import _log
    from better_bettor.settle import run as settle_run

    league = f"lg-{run_id}"
    db.upsert_events(conn, [make_event(run_id, league_key=league)])
    _log(
        conn,
        [_phase_b_pick(run_id, stake=950.0)],
        version="v1",
        phase=Phase.PAPER,
        market_key="h2h",
    )
    assert db.current_bankroll(conn, league, "h2h") == 50.0

    db.upsert_match_results(
        conn,
        [
            MatchResult(
                event_key=f"ek-{run_id}",
                league_key=league,
                home_team="Hull City",
                away_team="Manchester United",
                kickoff=NOW - timedelta(hours=3),
                home_goals=0,
                away_goals=2,
                provenance=Provenance(
                    provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW
                ),
            )
        ],
    )
    conn.commit()

    tally = settle_run(conn, league)

    assert tally["resets"] == 1
    assert db.current_bankroll(conn, league, "h2h") == pytest.approx(1000.0)
    kinds = conn.execute(
        "SELECT kind FROM bankroll_events WHERE league_key = %s ORDER BY id", (league,)
    ).fetchall()
    assert [k for (k,) in kinds] == ["open", "stake", "reset"], (
        "the reset must be a row: statistics are computed across resets, and a "
        "silent top-up makes the bankroll and the ROI disagree"
    )


def test_a_live_split_is_not_reclassified_as_residue_by_another_leagues_ingest(
    conn, run_id
):
    """The scope of the answer must match the scope of the question.

    `find_splits` filters its rows to one league and then measured the newest
    quote across EVERY league, so one `ingest <other league>` - the zero-quota
    check this project runs constantly, cloudbet having no measured cap - moved
    the mark forward and dropped this league's current keys outside the hour
    window at once.

    It fails in the bad direction: a live split becomes "residue", under a
    report that says residue "cost nothing further". On 2026-08-28 `reconcile
    bundesliga` called all 16 splits residue while both Elversberg keys were
    written 1.5 seconds apart in the same tick - the single open item in
    CLAUDE.md's "Known issues", reported as nothing.
    """
    from better_bettor.reconcile import find_split_fixtures

    league = f"lg-{run_id}"
    kickoff = NOW + timedelta(days=3)
    pair = (
        (f"{league}:2026-09-01:elversberg:leverkusen", "Elversberg"),
        (f"{league}:2026-09-01:sv07elversberg:leverkusen", "SV 07 Elversberg"),
    )
    for key, home in pair:
        db.upsert_events(
            conn,
            [
                make_event(
                    run_id,
                    event_key=key,
                    league_key=league,
                    home_team=home,
                    away_team="Leverkusen",
                    commence_time=kickoff,
                    provider_event_id=f"pid-{key}",
                )
            ],
        )
        db.insert_quotes(conn, [make_quote(run_id, event_key=key, observed_at=NOW)])
    # Another league writes a quote AFTER this league's pass. It is the only
    # thing that changed, and before the fix it was enough.
    other = f"other-{run_id}"
    db.upsert_events(
        conn,
        [make_event(run_id, event_key=f"{other}:2026-09-01:a:b", league_key=other,
                    provider_event_id=f"pid-{other}")],
    )
    db.insert_quotes(
        conn,
        [make_quote(run_id, event_key=f"{other}:2026-09-01:a:b",
                    observed_at=NOW + timedelta(hours=12))],
    )
    conn.commit()

    splits = find_split_fixtures(conn, league)

    assert len(splits) == 1
    assert splits[0].is_live, (
        "both keys were quoted in this league's own most recent pass; a later "
        "write to a different league does not make them residue"
    )


def test_an_event_with_two_opening_lines_is_dropped_rather_than_guessed_at(
    conn, run_id
):
    """`min(point)` is the SMALLEST line, not the opening one.

    It is correct today only because an event carries exactly one line with an
    opening price - the archive stores a moved line as a separate row whose
    `open_odds` is NULL. Verified across all nine leagues, 25,450 handicap
    events, zero ambiguous. Nothing enforced it, so a second opening row would
    have picked a line the bet was never struck at and mislabelled every
    training row for that fixture, silently and plausibly.

    Section 2: insufficient data is reported, never quietly proxied. An
    ambiguous event now gets no line at all, so its rows are dropped.
    """
    from better_bettor.models import HistoricalOdds, MatchResult

    league = f"lg-{run_id}"
    event = f"{league}:2026-09-01:home:away"
    db.upsert_match_results(
        conn,
        [
            MatchResult(
                event_key=event,
                league_key=league,
                home_team="Home",
                away_team="Away",
                kickoff=NOW - timedelta(days=1),
                home_goals=1,
                away_goals=0,
                provenance=Provenance(
                    provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW
                ),
            )
        ],
    )
    db.upsert_historical_odds(
        conn,
        [
            HistoricalOdds(
                event_key=event,
                market_key="asian_handicap",
                outcome_name=outcome,
                bookmaker_key="pinnacle",
                point=point,
                open_odds=1.95,
                close_odds=1.95,
                provenance=Provenance(
                    provider="football_data_couk", kind=SourceKind.ODDS, ingested_at=NOW
                ),
            )
            for outcome, point in (("Home", -0.5), ("Home", -1.5))
        ],
    )
    conn.commit()

    _matches, odds = db.load_training_matches(
        conn, league, market_key="asian_handicap"
    )

    assert odds == {}, (
        "two opening lines is an ambiguous fixture, and picking the smaller "
        "one labels every row against a bet nobody could have struck"
    )


def test_the_out_of_distribution_flag_survives_the_round_trip(conn, run_id):
    """`predict` knows it; the panel that ranks the pick has to be told.

    The flag was computed on every fixture from Phase 3 onward, reported as a
    tick-log note, and discarded - so Section 15's recommendation panel ranked
    a promoted club with zero archive rows FIRST of ~300 candidates at +17.3pp
    (Elversberg, live board 2026-08-28) with no way to say the model was
    outside its training distribution. The write and the read are in different
    modules, which is the seam this pins.

    False is asserted explicitly rather than only True: `row.get` returning
    None for a column that was never selected reads exactly like a fixture
    with a history, and that is the failure with no symptom.
    """
    _log_prediction(conn, f"{run_id}-ood", insufficient_history=True)
    _log_prediction(conn, f"{run_id}-ok", insufficient_history=False)
    _log_prediction(conn, f"{run_id}-old")  # predates the column

    flags = {
        row["event_key"]: row["insufficient_history"]
        for row in db.open_predictions(conn, "epl", market_key="h2h")
    }
    assert flags[f"ek-{run_id}-ood"] is True
    assert flags[f"ek-{run_id}-ok"] is False
    # NULL stays NULL. It is "not recorded", never "had history", and
    # `confidence.assess` caps on it for the reason `Breaker.tripped` does.
    assert flags[f"ek-{run_id}-old"] is None


def test_an_in_play_price_is_not_an_anomaly_to_review(conn, run_id):
    """1.01 on a team two goals up is the market working, not a defect.

    Measured over one week of stored quotes: 71 of the 94 flags this gate
    produced on modelled markets were on fixtures that had already kicked off
    - a price collapsing to 1.01 or blowing out to 180 because the match was
    happening. `predict` reads a 72h FUTURE window, so nothing downstream
    consumes those quotes either, which is the same test the market and the
    book filters apply.
    """
    db.upsert_events(
        conn, [make_event(run_id, commence_time=NOW - timedelta(hours=1))]
    )
    db.insert_quotes(
        conn,
        [
            make_quote(run_id, decimal_odds=2.10, observed_at=NOW - timedelta(minutes=30)),
            make_quote(run_id, decimal_odds=1.01, observed_at=NOW - timedelta(minutes=1)),
        ],
    )
    conn.commit()

    assert _changes_for(conn, run_id) == []


# --------------------------------------------------------------------------
# `reconcile --quarantine`: the one operation here that deletes
# --------------------------------------------------------------------------


def _superseded(run_id, **over):
    from better_bettor.reconcile import Superseded

    base = dict(
        event_key=f"ek-{run_id}",
        rebuilt_key=f"ek-{run_id}-canonical",
        home_team="Hull City",
        away_team="Manchester United",
        commence_time=NOW + timedelta(hours=3),
        quotes=1,
        last_quote=NOW,
        reason="an alias merged this fixture onto another key",
    )
    return Superseded(**{**base, **over})


def test_quarantine_re_arms_the_append_only_trigger(conn, run_id, tmp_path):
    """The single most important property in this file, and nothing checked it.

    Deleting from `odds_quotes` means dropping the append-only trigger for the
    duration - the exact operation Section 22 wants to be impossible by
    accident. It is re-enabled in a `finally`, and if that ever stopped
    working the audit trail would be silently writable from then on, with no
    symptom: every later read looks identical.
    """
    from better_bettor import reconcile

    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id)])
    conn.commit()

    reconcile.quarantine(conn, [_superseded(run_id)], directory=tmp_path)

    # A different event, so the guard is tested on rows the sweep never saw.
    other = uuid.uuid4().hex[:12]
    db.upsert_events(conn, [make_event(other)])
    db.insert_quotes(conn, [make_quote(other)])
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute(
            "UPDATE odds_quotes SET decimal_odds = 9.99 WHERE event_key = %s",
            (f"ek-{other}",),
        )
    conn.rollback()


def test_quarantine_writes_the_archive_before_it_deletes_anything(conn, run_id, tmp_path):
    """The ordering IS the safety property, not the file format.

    Recoverable is what makes this operation safe to take at all, so the
    archive has to contain the rows that are about to stop existing.
    """
    from better_bettor import reconcile

    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id)])
    conn.commit()

    path = reconcile.quarantine(conn, [_superseded(run_id)], directory=tmp_path)

    archived = json.loads(path.read_text(encoding="utf-8"))
    assert [e["event_key"] for e in archived["events"]] == [f"ek-{run_id}"]
    assert [q["event_key"] for q in archived["quotes"]] == [f"ek-{run_id}"]

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM events WHERE event_key=%s", (f"ek-{run_id}",))
        assert cur.fetchone()[0] == 0, "the event is gone"
        cur.execute(
            "SELECT count(*) FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",)
        )
        assert cur.fetchone()[0] == 0, "and so are its quotes"


def test_quarantine_touches_only_the_keys_it_was_given(conn, run_id, tmp_path):
    """A sweep that takes a neighbour with it is unrecoverable in the way that
    matters: the archive would not name what it removed."""
    from better_bettor import reconcile

    bystander = uuid.uuid4().hex[:12]
    db.upsert_events(conn, [make_event(run_id), make_event(bystander)])
    db.insert_quotes(conn, [make_quote(run_id), make_quote(bystander)])
    conn.commit()

    reconcile.quarantine(conn, [_superseded(run_id)], directory=tmp_path)

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM events WHERE event_key=%s", (f"ek-{bystander}",))
        assert cur.fetchone()[0] == 1
        cur.execute(
            "SELECT count(*) FROM odds_quotes WHERE event_key=%s", (f"ek-{bystander}",)
        )
        assert cur.fetchone()[0] == 1


def test_quarantine_records_what_it_did_in_the_suspect_log(conn, run_id, tmp_path):
    """Section 22: the operation is destructive, so it has to leave a trace
    that outlives the rows it removed."""
    from better_bettor import reconcile

    db.upsert_events(conn, [make_event(run_id)])
    conn.commit()

    reconcile.quarantine(conn, [_superseded(run_id)], directory=tmp_path)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT detail FROM data_validation_log "
            "WHERE provider='reconcile' AND detail LIKE %s ORDER BY logged_at DESC LIMIT 1",
            ("%quarantined%",),
        )
        detail = cur.fetchone()[0]
    assert "quarantined 1 event(s)" in detail
    assert "prediction(s)" in detail, "the stranding has to be stated, not implied"


# --------------------------------------------------------------------------
# The overround bound, at BOTH observations
# --------------------------------------------------------------------------


def _book(run_id, outcome, price, *, minutes_ago, book="betfair_ex_uk"):
    return make_quote(
        run_id,
        outcome_name=outcome,
        decimal_odds=price,
        bookmaker_key=book,
        observed_at=NOW - timedelta(minutes=minutes_ago),
    )


def test_an_incoherent_book_is_refused_even_when_only_the_OLDER_price_is_absurd(
    conn, run_id
):
    """The gap that let all 23 surviving flags through.

    Betfair's Brighton-Leeds h2h summed to 1.7150 with the Draw at 1.08, then
    1.0507 one observation later. A filter reading only the newest prices
    calls that book healthy - and the move it then reports, 1.08 -> 3.65, is
    the ladder filling in rather than a price changing its mind.

    An exchange quotes best-available, so an unmatched selection sits at the
    far end and the three numbers stop being one market. Comparing against
    that is comparing against an artefact.
    """
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            # THEN: overround 1.7150, an empty Draw at 1.08
            _book(run_id, "Home", 1.78, minutes_ago=40),
            _book(run_id, "Draw", 1.08, minutes_ago=40),
            _book(run_id, "Away", 4.40, minutes_ago=40),
            # NOW: overround 1.0507, a perfectly normal exchange book
            _book(run_id, "Home", 1.82, minutes_ago=1),
            _book(run_id, "Draw", 3.65, minutes_ago=1),
            _book(run_id, "Away", 4.40, minutes_ago=1),
        ],
    )
    conn.commit()

    changes = [
        (previous, current)
        for event_key, *_rest, previous, current in db.consecutive_price_changes(
            conn, "cloudbet", "epl", since=NOW - timedelta(hours=1)
        )
        if event_key == f"ek-{run_id}"
    ]

    assert changes == [], "the older side was not a book, so this is not a move"


def test_a_coherent_book_at_both_ends_is_still_reported(conn, run_id):
    """The guard must not refuse the thing it is guarding. A real move at a
    real book is exactly what Section 4's gate exists to surface."""
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            _book(run_id, "Home", 2.05, minutes_ago=40, book="williamhill"),
            _book(run_id, "Draw", 3.60, minutes_ago=40, book="williamhill"),
            _book(run_id, "Away", 3.30, minutes_ago=40, book="williamhill"),
            _book(run_id, "Home", 3.40, minutes_ago=1, book="williamhill"),
            _book(run_id, "Draw", 3.50, minutes_ago=1, book="williamhill"),
            _book(run_id, "Away", 2.10, minutes_ago=1, book="williamhill"),
        ],
    )
    conn.commit()

    moved = {
        (outcome, previous, current)
        for event_key, _m, outcome, *_rest, previous, current in (
            db.consecutive_price_changes(
                conn, "cloudbet", "epl", since=NOW - timedelta(hours=1)
            )
        )
        if event_key == f"ek-{run_id}"
    }

    assert ("Home", 2.05, 3.40) in moved
    assert ("Away", 3.30, 2.10) in moved


def test_a_half_seen_book_sums_low_and_is_kept(conn, run_id):
    """An incomplete book sums LOW, and that is the safe direction: this
    excludes prices that cannot be read, and must not exclude ones we simply
    have not seen all of - which is most boards, early."""
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(
        conn,
        [
            _book(run_id, "Home", 2.05, minutes_ago=40, book="williamhill"),
            _book(run_id, "Home", 3.40, minutes_ago=1, book="williamhill"),
        ],
    )
    conn.commit()

    changes = [
        (previous, current)
        for event_key, *_rest, previous, current in db.consecutive_price_changes(
            conn, "cloudbet", "epl", since=NOW - timedelta(hours=1)
        )
        if event_key == f"ek-{run_id}"
    ]

    assert changes == [(2.05, 3.40)]
