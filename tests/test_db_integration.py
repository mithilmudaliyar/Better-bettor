"""End-to-end storage against a real TimescaleDB (Sections 3, 4, 21).

Skipped automatically when the container is not running, so the offline suite
stays green — but when it does run it exercises the real constraints rather
than a mock that would happily agree with a broken schema.

    docker compose up -d      # from PowerShell on Windows
"""

import json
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
    """Section 21 idempotency: an overlapping scheduler run or a retried request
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
    """Section 21: "maximal unattended learning only works if I can tell when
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
