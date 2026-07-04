"""`backfill`, and the three-state distinction the audit trail turns on.

48% covered, and the uncovered part was the whole of `backfill()` - the
branch that decides whether a season reads as stored, as not published yet,
or as a failure. Those are three different rows in `ingestion_runs` and the
middle one is live on this machine every tick: the Bundesliga 2026/27 file
returns HTTP 300 and will until the season starts.

`cycle` collapsing that middle state into "refreshed" is already recorded in
`BackfillOutcome`'s own docstring as a report of work that did not happen.
This file is the same distinction one layer down, where the row is written.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from better_bettor import backfill as backfill_module
from better_bettor.sources import football_data
from better_bettor.sources.base import SourceUnavailable


class _Archive:
    """`fetch_season`'s first return value, in the shape the writers read."""

    results = ()
    odds = ()
    skipped = ()


@pytest.fixture
def runs(monkeypatch):
    """Every `record_run` this backfill writes, in order."""
    recorded: list[dict] = []

    class _Conn:
        def commit(self):
            pass

    @contextmanager
    def _connect():
        yield _Conn()

    monkeypatch.setattr(backfill_module.db, "connect", _connect)
    monkeypatch.setattr(
        backfill_module.db, "record_run", lambda conn, **kw: recorded.append(kw)
    )
    for name in ("store_raw_payload", "upsert_match_results", "upsert_historical_odds"):
        monkeypatch.setattr(backfill_module.db, name, lambda *a, **k: 0)
    return recorded


def _fetch_raises(exc):
    def _fetch(*_a, **_k):
        raise exc

    return _fetch


def test_a_season_that_has_not_started_is_skipped_and_never_failed(runs, monkeypatch):
    """The state this machine is in right now, on every single tick.

    football-data publishes a season's file when the season starts, so
    Bundesliga 2026/27 returns HTTP 300 and `SeasonNotPublished` says so. A
    league that has not kicked off is not a broken provider, and recording it
    as `failed` makes every pre-season tick read as an outage - which is how
    a real one stops being noticed.
    """
    monkeypatch.setattr(
        football_data,
        "fetch_season",
        _fetch_raises(football_data.SeasonNotPublished("2627 D1 is not published yet")),
    )

    outcome = backfill_module.backfill("bundesliga", ["2627"])

    assert outcome.not_published == ("2627",)
    assert outcome.stored == () and outcome.failed == ()
    assert outcome.exit_code == 0, "a season that has not started is not a failure"
    assert [r["outcome"] for r in runs] == ["skipped"]


def test_a_provider_outage_is_failed_and_never_skipped(runs, monkeypatch):
    """The other side of the same coin, and the one that must not be quiet.

    `skipped` is the state a reader scrolls past. An archive that went down
    has to be distinguishable from one that is not out yet, or the day the
    training data stops refreshing looks exactly like pre-season.
    """
    monkeypatch.setattr(
        football_data, "fetch_season", _fetch_raises(SourceUnavailable("502 from the archive"))
    )

    outcome = backfill_module.backfill("bundesliga", ["2526"])

    assert outcome.failed == ("2526",)
    assert outcome.not_published == () and outcome.stored == ()
    assert outcome.exit_code == 1
    assert [r["outcome"] for r in runs] == ["failed"]


def test_a_stored_season_says_so_and_exits_zero(runs, monkeypatch):
    monkeypatch.setattr(
        football_data, "fetch_season", lambda *a, **k: (_Archive(), "Date,HomeTeam\n")
    )

    outcome = backfill_module.backfill("bundesliga", ["2526"])

    assert outcome.stored == ("2526",)
    assert outcome.exit_code == 0
    assert [r["outcome"] for r in runs] == ["success"]


def test_one_bad_season_does_not_stop_the_ones_after_it(runs, monkeypatch):
    """A multi-season backfill is a loop, and the loop is the point.

    Twenty seasons behind one that 404s must still land, and the outcome has
    to carry all three groups rather than the first thing that went wrong -
    which is why `BackfillOutcome` has three tuples and not an exit code.
    """
    seasons = iter(
        [
            SourceUnavailable("502"),
            football_data.SeasonNotPublished("not out yet"),
            (_Archive(), "Date,HomeTeam\n"),
        ]
    )

    def _fetch(*_a, **_k):
        nxt = next(seasons)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(football_data, "fetch_season", _fetch)

    outcome = backfill_module.backfill("bundesliga", ["2324", "2627", "2526"])

    assert outcome.failed == ("2324",)
    assert outcome.not_published == ("2627",)
    assert outcome.stored == ("2526",)
    assert [r["outcome"] for r in runs] == ["failed", "skipped", "success"]


def test_an_automatic_backfill_does_not_claim_a_person_ran_it(runs, monkeypatch):
    """Section 22's audit trail, and the default that misattributed all of it.

    `trigger_reason` defaulted to `manual` while the only caller that reaches
    this in production is the loop - so essentially every backfill in the log
    claimed a human had run it, and a reader looking for what the loop did on
    its own would have found nothing and concluded it did nothing.
    """
    monkeypatch.setattr(
        football_data, "fetch_season", lambda *a, **k: (_Archive(), "Date,HomeTeam\n")
    )

    backfill_module.backfill("bundesliga", ["2526"], trigger_reason="scheduled")

    assert [r["trigger_reason"] for r in runs] == ["scheduled"]


def test_the_trim_switch_reaches_the_archive_and_not_only_the_live_board(monkeypatch, capsys):
    """`BB_STORE_UNMODELLED=0` stops `ingest` normalising markets nothing reads.
    The archive refills the same rows: the hosted loop backfills the current
    season EVERY tick, so a filter on the live path alone leaves
    asian_handicap growing forever on a 500 MB tier - and HOSTING.md's sizing
    already assumed it was gone. What is written must be what is counted, so
    the run row is asserted too."""

    class _Row:
        def __init__(self, market_key, point):
            self.market_key, self.point = market_key, point

    kept, priced = [], (
        _Row("h2h", None),
        _Row("totals", 2.5),
        _Row("totals", 3.5),          # a modelled market at a line we do not model
        _Row("asian_handicap", -0.5),
    )

    class _Arch:
        results, skipped = (), ()
        odds = priced

    recorded: list[dict] = []

    class _Conn:
        def commit(self):
            pass

    @contextmanager
    def _connect():
        yield _Conn()

    monkeypatch.setattr(backfill_module.db, "connect", _connect)
    monkeypatch.setattr(backfill_module.db, "record_run", lambda conn, **kw: recorded.append(kw))
    monkeypatch.setattr(backfill_module.db, "store_raw_payload", lambda *a, **k: 0)
    monkeypatch.setattr(backfill_module.db, "upsert_match_results", lambda *a, **k: 0)
    monkeypatch.setattr(
        backfill_module.db, "upsert_historical_odds",
        lambda conn, rows, **k: kept.extend(rows),
    )
    monkeypatch.setattr(football_data, "fetch_season", lambda *a, **k: (_Arch(), "csv"))

    monkeypatch.setenv("BB_STORE_UNMODELLED", "0")
    backfill_module.backfill("epl", ["2425"])

    assert [(r.market_key, r.point) for r in kept] == [("h2h", None), ("totals", 2.5)]
    assert recorded[-1]["quotes_written"] == 2, "the run row must count what was written"
    assert "dropped 2" in capsys.readouterr().out, "a refusal to record is reported"

    kept.clear()
    recorded.clear()
    monkeypatch.delenv("BB_STORE_UNMODELLED")
    backfill_module.backfill("epl", ["2425"])

    assert len(kept) == 4, "the default still records everything, for this laptop"
