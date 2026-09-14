"""`retention`, the only thing allowed to delete from `odds_quotes`.

Section 22 forbids casually discarding an append-only audit trail, so the
schema's `odds_quotes_retention_guard` trigger enforces the 30-day cutoff
server-side too - this test proves the trigger refuses a fresh row on its
own, independent of anything this script does, and that `retention.run`
exports before it deletes.

Skipped automatically when the container is not running, mirroring
test_db_integration.py.
"""

from __future__ import annotations

import gzip
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dotenv import load_dotenv

from better_bettor.models import Event, OddsQuote, Provenance, SourceKind
from better_bettor.storage import db

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

psycopg = pytest.importorskip("psycopg")
from better_bettor import retention

NOW = datetime.now(UTC)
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
            conn.execute(f'CREATE DATABASE "{target}"')
    return make_conninfo(**{**info, "dbname": target})


@pytest.fixture(scope="module")
def test_dsn():
    try:
        return _test_database_dsn(db.connection_string())
    except Exception as exc:  # noqa: BLE001 - any connection failure means skip
        pytest.skip(f"TimescaleDB not reachable ({exc}); run `docker compose up -d`")


@pytest.fixture(scope="module")
def conn(test_dsn):
    try:
        connection = psycopg.connect(test_dsn, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001 - any connection failure means skip
        pytest.skip(f"TimescaleDB not reachable ({exc}); run `docker compose up -d`")
    with connection:
        connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        connection.commit()
        yield connection


@pytest.fixture
def run_id():
    return uuid.uuid4().hex[:12]


def make_event(run_id):
    return Event(
        event_key=f"ek-{run_id}",
        sport_key="soccer_epl",
        league_key="epl",
        home_team="Hull City",
        away_team="Manchester United",
        commence_time=NOW + timedelta(hours=3),
        provider_event_id=f"pid-{run_id}",
        provenance=Provenance(provider="cloudbet", kind=SourceKind.ODDS, ingested_at=NOW),
    )


def make_quote(run_id, *, observed_at):
    return OddsQuote(
        event_key=f"ek-{run_id}",
        market_key="h2h",
        outcome_name="Hull City",
        decimal_odds=3.5,
        bookmaker_key="cloudbet",
        observed_at=observed_at,
        provenance=Provenance(provider="cloudbet", kind=SourceKind.ODDS, ingested_at=observed_at),
    )


def test_trigger_refuses_a_fresh_row_on_its_own(conn, run_id):
    """The database enforces the cutoff even if retention.py is never called
    or is called wrong - the guarantee lives in the trigger, not the script."""
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id, observed_at=NOW)])
    conn.commit()
    with (
        pytest.raises(psycopg.errors.RaiseException, match="append-only"),
        conn.cursor() as cur,
    ):
        cur.execute("DELETE FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",))
    conn.rollback()


def test_trigger_allows_deleting_a_row_past_the_window(conn, run_id):
    old = NOW - timedelta(days=retention.RETENTION_DAYS + 1)
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id, observed_at=old)])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",))
        assert cur.rowcount == 1
    conn.commit()


def test_run_exports_before_it_deletes(conn, test_dsn, run_id, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    old = NOW - timedelta(days=retention.RETENTION_DAYS + 1)
    db.upsert_events(conn, [make_event(run_id)])
    db.insert_quotes(conn, [make_quote(run_id, observed_at=old)])
    db.insert_quotes(conn, [make_quote(run_id, observed_at=NOW)])
    conn.commit()

    retention.run(apply=True, out_dir=tmp_path)

    exported = list(tmp_path.glob("*.csv.gz"))
    assert exported, "no export file was written"
    with gzip.open(exported[0], "rt") as fh:
        body = fh.read()
    assert f"ek-{run_id}" in body

    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM odds_quotes WHERE event_key=%s", (f"ek-{run_id}",)
        )
        # the old row was deleted; the fresh one, still under 30 days, remains
        assert cur.fetchone()[0] == 1
