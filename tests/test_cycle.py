"""The Phase A cycle (ingest -> predict -> settle).

The loop exists so the Phase A clock keeps running unattended, which makes its
failure behaviour matter more than its success behaviour. Two rules, tested here
because both are easy to lose: a step that fails must not stop the ones after
it, and a step that failed must never be summarised as one that found nothing.
"""

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from better_bettor import cycle
from better_bettor.backfill import BackfillOutcome
from better_bettor.cycle import StepResult, _step, render, run

NOW = datetime(2026, 8, 24, 9, 0, tzinfo=UTC)


def throwing(exc):
    """A zero-argument callable that raises, for the step-failure tests."""

    def raise_it(*_args, **_kwargs):
        raise exc

    return raise_it


@pytest.fixture
def stubbed(monkeypatch):
    """Replace the three steps with recorders. Returns the call log."""
    calls: list[str] = []

    @contextmanager
    def fake_connect(*_a, **_k):
        yield object()

    monkeypatch.setattr(cycle.db, "connect", fake_connect)

    def backfill(_league, seasons, *, trigger_reason="manual"):
        calls.append(f"backfill:{trigger_reason}")
        return BackfillOutcome(stored=tuple(seasons))

    def ingest(_league, _providers):
        calls.append("ingest")
        return 0

    def predict(_conn, _league, *, market, dry_run=False):
        calls.append("predict")
        return [object(), object()], []

    def settle(_conn, _league, *, market, now=None):
        calls.append("settle")
        # The shape `settle.run` really returns. It used to be the string
        # "1 won, 1 lost", which `_describe_settle` accepted because it was
        # `str(tally)` and would accept anything - so the stub was free to be
        # a different type from the thing it stood in for, and the step's whole
        # summary went untested.
        return {
            "won": 1, "lost": 1, "void": 0, "pending": 0, "overdue": 0,
            "profit": 1.0, "resets": 0,
        }

    monkeypatch.setattr("better_bettor.backfill.backfill", backfill)
    monkeypatch.setattr("better_bettor.ingest.ingest", ingest)
    monkeypatch.setattr("better_bettor.predict.run", predict)
    monkeypatch.setattr("better_bettor.settle.run", settle)
    return calls


# --------------------------------------------------------------------------
# Order and completion
# --------------------------------------------------------------------------


def test_the_three_steps_run_in_order(stubbed):
    # Ingest first so predict sees the freshest board; settle last so a fixture
    # that finished during the turn resolves in it.
    results = run("epl")
    assert stubbed == ["backfill:scheduled", "ingest", "predict", "settle"]
    # Step NAMES, which are unchanged - the suffix above is the call log
    # recording what the stub was told triggered it.
    assert [r.name for r in results] == ["backfill", "ingest", "predict", "settle"]
    assert all(r.ok for r in results)


def test_a_failed_ingest_does_not_stop_settlement(stubbed, monkeypatch):
    # A provider being down says nothing about whether yesterday's matches
    # finished, and those results are already in the database.
    monkeypatch.setattr(
        "better_bettor.ingest.ingest", throwing(TimeoutError("provider unreachable"))
    )

    results = run("epl")
    assert stubbed == ["backfill:scheduled", "predict", "settle"]
    assert results[1].name == "ingest" and not results[1].ok
    assert all(r.ok for r in results[2:])


def test_a_non_zero_ingest_exit_code_is_a_failure_not_a_summary(stubbed, monkeypatch):
    monkeypatch.setattr("better_bettor.ingest.ingest", lambda _league, _p: 2)
    results = run("epl")
    assert not results[1].ok
    assert "exited 2" in results[1].error


def test_a_failed_predict_does_not_stop_settlement(stubbed, monkeypatch):
    monkeypatch.setattr("better_bettor.predict.run", throwing(ValueError("no model")))
    results = run("epl")
    assert stubbed == ["backfill:scheduled", "ingest", "settle"]
    assert not results[2].ok
    assert results[3].ok


# --------------------------------------------------------------------------
# A failure is never a quiet nothing
# --------------------------------------------------------------------------


def test_a_failed_step_is_not_reported_as_having_found_nothing():
    failed = _step("ingest", throwing(RuntimeError("down")))
    assert not failed.ok
    # The distinction the module exists for: this must not read as "0 quotes".
    assert failed.summary == "did not run"
    assert "RuntimeError" in failed.error


def test_a_step_that_genuinely_found_nothing_is_a_success():
    quiet = _step("predict", lambda: "0 outcomes logged")
    assert quiet.ok
    assert quiet.error is None


def test_the_traceback_is_kept_rather_than_only_the_message():
    failed = _step("ingest", throwing(RuntimeError("down")))
    assert "Traceback" in failed.error


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def test_a_clean_turn_renders_without_a_failure_section(stubbed):
    text = render("epl", "h2h", run("epl"), now=NOW)
    assert "[ok  ] ingest" in text
    assert "Failures" not in text


def test_a_failed_turn_prints_the_failure_in_full():
    results = [
        StepResult("ingest", "did not run", error="TimeoutError: gone\nTraceback..."),
        StepResult("settle", "1 won"),
    ]
    text = render("epl", "h2h", results, now=NOW)
    assert "[FAIL] ingest" in text
    assert "TimeoutError: gone" in text
    assert "[ok  ] settle" in text


def test_the_exit_code_is_non_zero_only_when_a_step_failed(stubbed, monkeypatch):
    assert cycle.main(["epl"]) == 0

    monkeypatch.setattr("better_bettor.settle.run", throwing(RuntimeError("db gone")))
    assert cycle.main(["epl"]) == 1


def test_a_turn_that_finds_nothing_to_do_still_exits_zero(stubbed, monkeypatch):
    # An empty board out of season is not a failure, and a scheduler that
    # treated it as one would alert every night for months.
    monkeypatch.setattr(
        "better_bettor.predict.run",
        lambda _c, _league, *, market, dry_run=False: ([], []),
    )
    monkeypatch.setattr(
        "better_bettor.settle.run",
        lambda _c, _league, *, market, now=None: {
            "won": 0, "lost": 0, "void": 0, "pending": 0, "overdue": 0,
            "profit": 0.0, "resets": 0,
        },
    )
    assert cycle.main(["epl"]) == 0


def test_the_tick_line_names_the_note_kinds_rather_than_counting_them():
    """"40 note(s)" is what this printed while the pipeline was broken.

    On 2026-08-27 the-odds-api's twenty books were failing to translate on 61%
    of fixtures, three leagues logged zero h2h outcomes, and the reason was in
    those notes in plain English. A bare count cannot separate a quiet Tuesday
    from a pipeline that has stopped working, and both read as a successful
    tick.
    """
    notes = [
        "efl_champ:2026-08-29:wolves:stoke: only 1 book(s) price the full market",
        "efl_champ:2026-08-29:derby:swansea: only 1 book(s) price the full market",
        "efl_champ:2026-08-29:bolton:lincolncity: no live h2h price within the age bound",
    ]

    line = cycle._describe_predict([], notes)

    assert "3 note(s)" in line
    assert "2x only N book(s) price the full market" in line
    assert "1x no live h2h price within the age bound" in line


def test_note_kinds_stay_readable_when_there_are_many():
    line = cycle._describe_predict([], [f"e{i}: reason number {i}" for i in range(9)])
    # Nine fixtures, nine kinds after the digits are blanked - so this is the
    # cap doing its job rather than a grouping failure.
    assert "and 6 other kind(s)" not in line, "digits are blanked, so these group"
    assert "9x reason number N" in line


def test_a_tick_with_nothing_to_report_says_nothing_extra():
    assert cycle._describe_predict([], []) == "0 outcomes logged"


def test_a_dry_run_does_not_claim_to_have_logged_anything():
    """"36 outcomes logged" printed directly above a note saying "nothing
    written" - two answers to one question on one line, which is the defect
    `dashboard`'s own docstring forbids one layer up."""
    assert "none logged" in cycle._describe_predict([1, 2], [], written=False)
    assert "logged" in cycle._describe_predict([1, 2], [])
    assert "none logged" not in cycle._describe_predict([1, 2], [])


def test_the_settlement_line_leads_with_what_needs_a_person():
    """It was `str(tally)` - a raw dict repr, in the log a human reads.

    Every count carried equal weight there, so `pending: 35` and `overdue: 12`
    looked the same, and only the second needs anyone. The same fix
    `_describe_predict` already got when it printed `N note(s)`: a count is not
    a summary.
    """
    from better_bettor.cycle import _describe_settle

    quiet = _describe_settle(
        {"won": 8, "lost": 12, "void": 0, "pending": 9, "overdue": 0,
         "profit": -4.0, "resets": 0}
    )
    assert quiet == "20 settled (won 8, lost 12, void 0), 9 pending, -4.00 units"
    assert "{" not in quiet, "a dict repr is not a summary"

    loud = _describe_settle(
        {"won": 0, "lost": 0, "void": 0, "pending": 35, "overdue": 12,
         "profit": 0.0, "resets": 0}
    )
    assert "12 OVERDUE" in loud
    assert loud.endswith("12 OVERDUE (>7d, no result)"), "last, so the eye lands on it"


def test_a_settlement_line_with_nothing_to_report_says_so_briefly():
    """A quiet tick must stay quiet, or the loud one stops standing out."""
    from better_bettor.cycle import _describe_settle

    assert _describe_settle(
        {"won": 0, "lost": 0, "void": 0, "pending": 0, "overdue": 0,
         "profit": 0.0, "resets": 0}
    ) == "0 settled"


def test_an_automatic_backfill_is_not_logged_as_a_manual_one(stubbed):
    """Section 22 asks for an audit trail, not a plausible one.

    `trigger_reason` was hardcoded to "manual" inside `backfill`, and `cycle`
    calls it on every tick - the step that made Phase A able to exit at all.
    So essentially every backfill in `ingestion_runs` claimed a person had run
    it, and a reader looking for what the loop did unattended would find
    nothing and conclude it had done nothing.
    """
    run("epl")
    assert "backfill:scheduled" in stubbed
    assert "backfill:manual" not in stubbed


def test_a_league_with_no_markets_only_ingests(stubbed):
    """NBA has no model and no results archive on football-data. Its turn is
    the live board and nothing else: a backfill would fail on a league
    football-data does not carry, and nothing would read it if it did."""
    results = run("nba", markets=())
    assert stubbed == ["ingest"]
    assert [r.name for r in results] == ["ingest"]
