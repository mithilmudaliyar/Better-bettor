"""`migrate`, the command that moves the store off the laptop.

Rehearsed end to end against a throwaway `postgres:17-alpine` before these
tests existed: 144,853 rows in 12.6s, row counts and float sums identical on
both sides, and `service status` / `status epl` rendering the same numbers
from the target as from the source.

That rehearsal found the defect the `shared_columns` tests below pin, which is
the whole argument for rehearsing a migration rather than reasoning about one.
"""

from __future__ import annotations

import os

import pytest

from better_bettor import migrate


def test_the_plan_never_moves_the_archive():
    """733 MB of it is a free re-download, and shipping it is the expensive
    way to do a cheap thing. The plan prints the backfill command instead."""
    tables = [c.table for c in migrate.PLAN]

    assert "historical_odds" not in tables
    assert "match_results" not in tables
    assert "predictions" in tables, "the one table nothing can re-derive"


def test_events_are_copied_before_what_references_them():
    """`event_provider_ids` -> `events` is the schema's only foreign key,
    checked against the live database rather than assumed. Copy them the
    other way round and the migration fails on the first row."""
    tables = [c.table for c in migrate.PLAN]

    assert tables.index("events") < tables.index("event_provider_ids")


def test_quotes_are_narrowed_to_what_the_pipeline_reads():
    """76% of `odds_quotes` is markets nothing consumes and another 5% is a
    line we do not model - 449k of 591k rows, measured. `raw_payloads` keeps
    the provider's original response, so nothing about what was quoted is
    lost by leaving them behind."""
    quotes = next(c for c in migrate.PLAN if c.table == "odds_quotes")

    assert "market_key IN (" in quotes.where
    assert "'h2h'" in quotes.where and "'totals'" in quotes.where
    assert "soccer.correct_score" not in quotes.where


def test_a_password_never_reaches_the_terminal():
    """A migration that prints its DSN has leaked the password into a
    scrollback nobody will think to clear."""
    line = migrate.redacted(
        "postgresql://postgres.abcd:hunter2@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
    )

    assert "hunter2" not in line
    assert "postgres.abcd" not in line
    assert "pooler.supabase.com" in line and "5432" in line


def test_a_missing_target_says_which_pooler_to_use():
    """The transaction pooler looks identical and fails intermittently:
    psycopg promotes a repeated query to a prepared statement, and
    transaction-mode pooling cannot carry those across connections. Naming it
    in the error is cheaper than debugging it later."""
    with pytest.raises(SystemExit) as raised:
        migrate.target_dsn("A_NAME_NOTHING_SETS")

    message = str(raised.value)
    assert "SESSION POOLER" in message
    assert "5432" in message


def test_the_plan_names_the_backfill_it_deliberately_skips():
    counts = dict.fromkeys((c.table for c in migrate.PLAN), 0)

    text = migrate.render_plan(counts, target_env="SUPABASE_URL")

    assert "better_bettor.backfill" in text
    assert "$SUPABASE_URL" in text, "the command must be runnable as printed"


# --------------------------------------------------------------------------
# The defect the rehearsal found
# --------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, columns):
        self._columns = columns

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, _sql, _params=None):
        pass

    def fetchall(self):
        return [(c,) for c in self._columns]


class _FakeConn:
    """A connection that knows only its column order, which is the whole
    subject of the function under test."""

    def __init__(self, columns):
        self._columns = columns

    def cursor(self):
        return _FakeCursor(self._columns)


def test_columns_are_matched_by_name_not_position():
    """The defect the first rehearsal hit, in one test.

    This store grew `predictions.insufficient_history` by ALTER TABLE, which
    APPENDS; a database built fresh from schema.sql gets it from CREATE
    TABLE, in the middle. Binary COPY is positional, so `SELECT *` lines the
    two up wrongly - it failed with `incorrect binary data format ... column
    insufficient_history`, and it failed loudly ONLY because the types
    happened to disagree. Two TEXT columns swapped would have copied silently
    into the wrong fields, on the one table nothing can re-derive.
    """
    source = _FakeConn(["id", "event_key", "stake", "insufficient_history"])
    target = _FakeConn(["id", "event_key", "insufficient_history", "stake"])

    shared, dropped = migrate.shared_columns(source, target, "predictions")

    assert shared == ["id", "event_key", "insufficient_history", "stake"]
    assert dropped == []


def test_a_column_the_target_lacks_is_reported_rather_than_dropped_quietly():
    """A migration that silently drops a column is this project's recurring
    failure applied to data that cannot be fetched again."""
    source = _FakeConn(["id", "event_key", "a_column_added_since"])
    target = _FakeConn(["id", "event_key"])

    shared, dropped = migrate.shared_columns(source, target, "predictions")

    assert shared == ["id", "event_key"]
    assert dropped == ["a_column_added_since"]


def test_the_projection_survives_a_where_clause():
    """`odds_quotes` is the only copy with a predicate AND the largest, so a
    projection that mangled its WHERE would take the whole migration with
    it."""
    quotes = next(c for c in migrate.PLAN if c.table == "odds_quotes")

    rewritten = quotes.select().replace("SELECT *", 'SELECT "a", "b"', 1)

    assert rewritten.startswith('SELECT "a", "b" FROM odds_quotes WHERE ')
    assert "market_key IN (" in rewritten


def test_the_consumed_market_list_is_derived_and_not_copied():
    """The defect this constant shipped with, for about forty minutes.

    It was hand-written as four keys and the alias table has six: `ML` and
    `Totals` are odds-api.io's spellings. That connector is dropped from
    `odds_providers` today and CLAUDE.md records it as "one registry line away
    from returning" - at which point a hand-maintained copy would have
    silently dropped every quote it produced, on a migration, with no error.

    Rule 3, committed by the file that quotes rule 3.
    """
    from better_bettor.canonical import MARKET_ALIASES

    assert set(migrate.CONSUMED_MARKETS) == set(MARKET_ALIASES)
    assert "ML" in migrate.CONSUMED_MARKETS


def test_every_table_in_the_schema_is_either_copied_or_deliberately_not():
    """A table added later must not be silently left behind.

    `PLAN` is a hand-written list, and the schema is the source of truth. The
    failure mode is the quiet one: someone adds a table, the migration says
    nothing about it, and the hosted database is missing data nobody notices
    until they look for it. This is the registry/translator/fetcher rule in a
    third place - a fact declared in one file and consumed in another needs
    something that fails when they drift.

    A new table forces a CHOICE here: copy it, or say why not. Both are fine;
    silence is not.
    """
    import re
    from pathlib import Path

    from better_bettor.storage import db as storage

    schema = (Path(storage.__file__).parent / "schema.sql").read_text(encoding="utf-8")
    in_schema = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema))

    copied = {c.table for c in migrate.PLAN}
    # Re-derivable or reconstruction-only, each for a stated reason.
    deliberately_not = {
        "historical_odds",  # 680 MB, a free re-download from football-data
        "match_results",  # 53 MB, the same
        "raw_payloads",  # reconstruction material; not needed to resume
    }

    unaccounted = in_schema - copied - deliberately_not
    assert not unaccounted, (
        f"table(s) in schema.sql that the migration neither copies nor "
        f"excludes: {sorted(unaccounted)}. Add to PLAN, or to the exclusion "
        f"set with the reason."
    )


def test_a_transaction_pooler_target_is_refused_before_it_can_connect():
    """The set-but-wrong case, which the "not set" message could not reach.
    Port 6543 with the pgbouncer parameter dies on an unactionable parse error;
    without it, it connects and then breaks prepared statements silently. One
    paste of the dashboard's Prisma snippet produces both, and it cost the loop
    24 hours on 2026-08-31."""
    for dsn in (
        "postgresql://u:p@aws-0.pooler.supabase.com:6543/postgres?pgbouncer=true",
        "postgresql://u:p@aws-0.pooler.supabase.com:6543/postgres",
    ):
        os.environ["A_POOLER_TEST_VAR"] = dsn
        try:
            with pytest.raises(RuntimeError) as raised:
                migrate.target_dsn("A_POOLER_TEST_VAR")
        finally:
            del os.environ["A_POOLER_TEST_VAR"]

        message = str(raised.value)
        assert "6543" in message and "5432" in message
        assert "A_POOLER_TEST_VAR" in message, "the message must name the variable to fix"
