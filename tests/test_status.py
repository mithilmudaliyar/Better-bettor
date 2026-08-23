"""Per-market status and the Phase A -> B decision (Sections 11, 17).

Section 17 asks for hit rate, unit ROI and calibration kept apart rather than
blended. These tests pin the denominators, because that is where blending
sneaks in: a hit rate over all predictions including voids, or an ROI over
predictions that never carried a stake, both look like numbers and are not.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.paper import Phase, Result, calibration_error
from better_bettor.status import render, summarize

START = datetime(2026, 1, 1, tzinfo=UTC)


def settled(probability, result, *, stake=0.0, returned=0.0, price=2.0):
    return {
        "predicted_at": START,
        "outcome_name": "Home",
        "predicted_probability": probability,
        "odds_at_prediction": price,
        "stake": stake,
        "phase": "A",
        "model_version": "v1",
        "result": result,
        "returned": returned,
        "closing_odds": None,
    }


def status_of(rows, *, phase=Phase.OBSERVE, days=30, bankroll=None):
    return summarize(
        rows,
        league_key="epl",
        market_key="h2h",
        phase=phase,
        entered_at=START,
        bankroll=bankroll,
        now=START + timedelta(days=days),
    )


def test_a_phase_a_market_has_a_hit_rate_and_no_roi():
    """Zero return would be a fabricated number. Nothing was staked, so there
    is no return to report."""
    status = status_of([settled(0.6, "won"), settled(0.6, "lost")])
    assert status.hit_rate == pytest.approx(0.5)
    assert status.roi is None
    assert status.staked_bets == 0


def test_voids_are_excluded_from_the_hit_rate_denominator():
    status = status_of([settled(0.6, "won"), settled(0.6, "void")])
    assert status.hit_rate == 1.0, "a void is not a loss"
    assert status.settled == 2


def test_roi_counts_only_predictions_that_carried_a_stake():
    rows = [
        settled(0.6, "won", stake=10.0, returned=20.0),
        settled(0.6, "lost", stake=10.0, returned=0.0),
        settled(0.6, "won"),  # shadow: settles, stakes nothing
    ]
    status = status_of(rows)
    assert status.staked_bets == 2
    assert status.roi == pytest.approx(0.0)


def test_calibration_is_absent_rather_than_perfect_when_nothing_resolved():
    assert calibration_error([]) is None
    assert calibration_error([(0.6, Result.VOID)]) is None, (
        "0.0 is the value of perfect calibration; it must not also mean "
        "'could not be measured'"
    )


def test_a_perfectly_calibrated_run_scores_near_zero():
    rows = [(0.5, Result.WON)] * 50 + [(0.5, Result.LOST)] * 50
    assert calibration_error(rows) == pytest.approx(0.0, abs=1e-9)


def test_a_confidently_wrong_run_scores_badly():
    rows = [(0.9, Result.LOST)] * 100
    assert calibration_error(rows) == pytest.approx(0.9, abs=1e-9)


def test_phase_a_is_held_while_any_bar_is_unmet():
    early = status_of([settled(0.5, "won")], days=1)
    assert early.assessment.phase is Phase.OBSERVE
    assert not early.assessment.ready
    assert "days elapsed" in early.assessment.reason


def test_a_market_clears_phase_a_only_on_both_bars_and_calibration():
    rows = [settled(0.5, "won")] * 100 + [settled(0.5, "lost")] * 100
    status = status_of(rows, days=30)
    assert status.assessment.ready
    assert status.assessment.phase is Phase.PAPER


def test_an_uncalibrated_market_is_held_even_with_enough_time_and_volume():
    rows = [settled(0.9, "lost")] * 200
    status = status_of(rows, days=30)
    assert not status.assessment.ready
    assert "calibration error" in status.assessment.reason


def test_a_market_nobody_has_predicted_on_is_not_started_rather_than_observing():
    output = render(None, league_key="epl", market_key="totals")
    assert "not started" in output
    assert "not the same as Phase A" in output


def test_unmeasurable_numbers_print_their_reason_not_a_zero():
    output = render(status_of([]), league_key="epl", market_key="h2h")
    assert "not measurable" in output
    assert "no prediction carried a stake" in output
    assert "0.0%" not in output
