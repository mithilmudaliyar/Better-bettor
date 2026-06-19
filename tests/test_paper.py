"""Paper-trading rules (Sections 11-13).

Each of these encodes a way the simulated P&L would silently become wrong: a
stake sized as if ten bets on one match were independent, a void counted as a
loss, Kelly applied to a model that has not earned it, a phase gate passed
because a check could not be run.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import paper
from better_bettor.paper import (
    DEFAULT_BANKROLL,
    FLAT_UNTIL_SETTLED,
    FULL_KELLY_AFTER_SETTLED,
    MAX_EVENT_EXPOSURE_FRACTION,
    MAX_STAKE_FRACTION,
    Phase,
    PhaseCriteria,
    Result,
    Selection,
    assess_phase_a,
    kelly_fraction,
    needs_reset,
    phase_a_progress,
    profit_of,
    ramp_weight,
    scale_for_correlation,
    settle,
    stake_for,
)

NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)


def selection(probability=0.6, price=2.0, outcome="Home"):
    return Selection(
        event_key="epl:2026-08-22:a:b",
        market_key="h2h",
        outcome_name=outcome,
        probability=probability,
        price=price,
    )


# --------------------------------------------------------------------------
# Edge and Kelly
# --------------------------------------------------------------------------


def test_edge_is_expected_profit_per_unit_staked():
    assert selection(0.6, 2.0).edge == pytest.approx(0.2)
    assert selection(0.4, 2.0).edge == pytest.approx(-0.2)


def test_kelly_is_zero_for_a_price_that_is_not_worth_taking():
    # A negative edge is not a small bet; it is no bet. Laying the other side is
    # a different instrument.
    assert kelly_fraction(0.4, 2.0) == 0.0
    assert kelly_fraction(0.5, 2.0) == 0.0


def test_kelly_grows_with_the_edge():
    small = kelly_fraction(0.55, 2.0)
    large = kelly_fraction(0.75, 2.0)
    assert 0 < small < large < 1


def test_an_impossible_probability_or_price_stakes_nothing_rather_than_raising():
    # These arrive from a model and a feed, so they are inputs, not constants.
    for probability, price in ((0.0, 2.0), (1.0, 2.0), (0.6, 1.0), (0.6, 0.5)):
        assert kelly_fraction(probability, price) == 0.0


# --------------------------------------------------------------------------
# The Kelly ramp (Section 12)
# --------------------------------------------------------------------------


def test_a_new_market_stakes_flat_not_kelly():
    # Kelly sizes by an edge estimate, so a market that has just cleared Phase A
    # would stake hardest exactly when it knows least.
    assert ramp_weight(0) == 0.0
    assert ramp_weight(FLAT_UNTIL_SETTLED) == 0.0


def test_the_ramp_completes_only_after_a_real_settled_record():
    assert ramp_weight(FULL_KELLY_AFTER_SETTLED) == 1.0
    midpoint = (FLAT_UNTIL_SETTLED + FULL_KELLY_AFTER_SETTLED) // 2
    assert 0.0 < ramp_weight(midpoint) < 1.0


def test_a_seasoned_market_stakes_more_than_a_new_one_on_the_same_bet():
    bet = selection(0.7, 2.0)
    new = stake_for(bet, bankroll=1000, settled_bets=0)
    seasoned = stake_for(bet, bankroll=1000, settled_bets=FULL_KELLY_AFTER_SETTLED)
    assert 0 < new < seasoned


def test_no_stake_is_placed_on_a_negative_edge():
    assert stake_for(selection(0.4, 2.0), bankroll=1000, settled_bets=1000) == 0.0


def test_the_per_bet_cap_holds_even_for_an_enormous_edge():
    huge = selection(0.95, 10.0)
    stake = stake_for(huge, bankroll=1000, settled_bets=FULL_KELLY_AFTER_SETTLED)
    assert stake <= 1000 * MAX_STAKE_FRACTION + 1e-9


def test_an_empty_bankroll_stakes_nothing():
    assert stake_for(selection(), bankroll=0.0, settled_bets=1000) == 0.0


# --------------------------------------------------------------------------
# Correlated exposure (Section 13)
# --------------------------------------------------------------------------


def test_stakes_on_one_event_are_capped_in_aggregate_not_only_per_bet():
    # Match winner, totals and props on one game share an underlying result, so
    # per-bet caps alone understate exposure to that single result.
    stakes = {f"leg-{i}": 20.0 for i in range(10)}
    scaled = scale_for_correlation(stakes, bankroll=1000)
    assert sum(scaled.values()) <= 1000 * MAX_EVENT_EXPOSURE_FRACTION + 0.05


def test_scaling_preserves_the_models_relative_sizing():
    # Which selection the model rates as best value is information; truncating
    # the last bet to zero would throw it away.
    stakes = {"a": 60.0, "b": 30.0, "c": 10.0}
    scaled = scale_for_correlation(stakes, bankroll=1000)
    assert scaled["a"] > scaled["b"] > scaled["c"] > 0
    assert scaled["a"] / scaled["b"] == pytest.approx(60 / 30, rel=0.02)


def test_a_set_already_within_the_cap_is_left_alone():
    stakes = {"a": 5.0, "b": 5.0}
    assert scale_for_correlation(stakes, bankroll=1000) == stakes


# --------------------------------------------------------------------------
# Settlement (Section 12)
# --------------------------------------------------------------------------


def test_a_winner_returns_stake_plus_profit():
    result = settle(stake=10.0, price=2.5, won=True)
    assert result.result is Result.WON
    assert result.returned == pytest.approx(25.0)
    assert profit_of(result, 10.0) == pytest.approx(15.0)


def test_a_loser_returns_nothing_and_loses_the_stake():
    result = settle(stake=10.0, price=2.5, won=False)
    assert result.result is Result.LOST
    assert result.returned == 0.0
    assert profit_of(result, 10.0) == pytest.approx(-10.0)


def test_a_void_is_neither_a_win_nor_a_loss():
    # Counted as a push at even money it would quietly flatter the win rate.
    result = settle(stake=10.0, price=2.5, won=True, voided=True)
    assert result.result is Result.VOID
    assert result.returned == pytest.approx(10.0)
    assert profit_of(result, 10.0) == 0.0


def test_a_void_returns_the_stake_regardless_of_which_way_the_match_went():
    for won in (True, False):
        assert settle(stake=10.0, price=2.5, won=won, voided=True).returned == 10.0


def test_a_zero_stake_shadow_prediction_settles_through_the_same_path():
    # Section 11: a Phase A record is structurally a settled bet with stake 0,
    # so the calibration and bucketing machinery needs no special case.
    result = settle(stake=0.0, price=2.5, won=True)
    assert result.result is Result.WON
    assert result.returned == 0.0
    assert profit_of(result, 0.0) == 0.0


# --------------------------------------------------------------------------
# Bankroll (Section 13)
# --------------------------------------------------------------------------


def test_a_depleted_paper_bankroll_is_reset_rather_than_halted():
    assert needs_reset(50.0, starting=DEFAULT_BANKROLL) is True
    assert needs_reset(500.0, starting=DEFAULT_BANKROLL) is False


# --------------------------------------------------------------------------
# Phase A exit (Section 11)
# --------------------------------------------------------------------------


def test_both_bars_must_be_met_not_either():
    criteria = PhaseCriteria(min_days=14, min_resolved=200)
    plenty_of_time = assess_phase_a(
        started_at=NOW - timedelta(days=60), now=NOW,
        resolved=10, calibration_error=0.01, criteria=criteria,
    )
    plenty_of_data = assess_phase_a(
        started_at=NOW - timedelta(days=1), now=NOW,
        resolved=5000, calibration_error=0.01, criteria=criteria,
    )
    assert plenty_of_time.phase is Phase.OBSERVE
    assert plenty_of_data.phase is Phase.OBSERVE
    assert "resolved predictions" in plenty_of_time.reason
    assert "days elapsed" in plenty_of_data.reason


def test_a_market_meeting_everything_moves_to_paper_betting():
    assessment = assess_phase_a(
        started_at=NOW - timedelta(days=60), now=NOW, resolved=500, calibration_error=0.01
    )
    assert assessment.phase is Phase.PAPER
    assert assessment.ready is True
    assert "cleared Phase A" in assessment.reason


def test_a_calibration_check_that_cannot_be_run_holds_the_market_back():
    # Section 4 applies to gates as much as to data: not measurable is not the
    # same as measured and passed.
    assessment = assess_phase_a(
        started_at=NOW - timedelta(days=60), now=NOW, resolved=500, calibration_error=None
    )
    assert assessment.phase is Phase.OBSERVE
    assert "not yet measurable" in assessment.reason


def test_calibration_is_not_graded_before_the_sample_it_is_graded_on_exists():
    """Two settled observations do not have a calibration error.

    An expected calibration error is a weighted average of per-bin observed
    frequencies; from two observations every occupied bin holds one point and
    the frequency is 0 or 1, so the statistic measures rounding. The live board
    reported `calibration error 0.429 > 0.05` beside `2/200 resolved
    predictions` - a noise number presented as a failed criterion, which is
    this project's None-as-False mistake and sends a reader hunting for a
    problem in the model that is really in the sample size.

    Nothing about the decision changes: volume already holds the market, and
    calibration is still required the moment it can be measured.
    """
    assessment = assess_phase_a(
        started_at=NOW - timedelta(days=3),
        now=NOW,
        resolved=2,
        calibration_error=0.429,
    )

    assert assessment.phase is Phase.OBSERVE
    assert "2/200 resolved predictions" in assessment.reason
    assert "calibration" not in assessment.reason, assessment.reason


def test_a_badly_calibrated_model_stays_in_phase_a_however_long_it_runs():
    assessment = assess_phase_a(
        started_at=NOW - timedelta(days=3650), now=NOW, resolved=100_000,
        calibration_error=0.4,
    )
    assert assessment.phase is Phase.OBSERVE
    assert "calibration error" in assessment.reason


def test_progress_tracks_the_slower_of_the_two_bars():
    criteria = PhaseCriteria(min_days=10, min_resolved=100)
    # Time is nearly done, data barely started: progress follows the data.
    progress = phase_a_progress(
        started_at=NOW - timedelta(days=9), now=NOW, resolved=10, criteria=criteria
    )
    assert progress == pytest.approx(0.1)
    assert (
        phase_a_progress(
            started_at=NOW - timedelta(days=99), now=NOW, resolved=99_999, criteria=criteria
        )
        == 1.0
    )


# --------------------------------------------------------------------------
# Multiple comparisons (Section 19)
# --------------------------------------------------------------------------


def test_a_single_test_gets_the_familiar_z():
    """An uncorrected call must return the number everyone recognises, not a
    silently different one."""
    assert paper.corrected_z(1) == pytest.approx(1.96, abs=0.001)


def test_searching_more_markets_widens_the_interval():
    assert paper.corrected_z(9) > paper.corrected_z(1)
    assert paper.corrected_z(18) > paper.corrected_z(9)


def test_the_correction_is_bonferroni_not_sidak():
    """Sidak is exact only under independence, and these tests are not
    independent — one model class, overlapping seasons, correlated errors. Being
    slightly too strict is the right direction to be wrong when the consequence
    is real money."""
    from scipy.stats import norm

    assert paper.corrected_z(18) == pytest.approx(
        float(norm.ppf(1 - (0.05 / 18) / 2)), abs=1e-9
    )


def test_a_family_size_below_one_is_an_error_not_a_silent_one():
    with pytest.raises(ValueError, match="at least 1"):
        paper.corrected_z(0)


def test_the_ligue_1_interval_that_looked_significant_stops_looking_significant():
    """The real case this exists for. Uncorrected, a 4,687-bet sample came back
    [-9.29%, -0.02%] — excluding zero. Corrected for the 18 combinations that
    were actually searched, it includes zero again."""
    import math

    n, mean, sd = 4687, -0.0465, 1.234  # sd chosen to reproduce the observed width
    uncorrected = paper.corrected_z(1) * sd / math.sqrt(n)
    corrected = paper.corrected_z(18) * sd / math.sqrt(n)
    assert mean + uncorrected < 0, "uncorrected, the interval excludes zero"
    assert mean + corrected > 0, "corrected for the search, it no longer does"


def test_the_reliability_table_adds_up_to_the_calibration_error_beside_it():
    """One binning, two readers - it was the same loop written twice.

    Section 18's reliability panel exists to EXPLAIN the expected calibration
    error `status` prints. It had its own copy of the binning, identical line
    for line, so a change to either would have shown a table that does not add
    up to the statistic beside it - and `dashboard`'s own docstring already
    forbids exactly this: it "composes rather than recomputes... because a
    dashboard computing ROI its own way would eventually disagree with the gate
    that promotes on it, and then the interesting question is which one is
    lying." `_standing` was caught breaking the same rule the day before.

    The ECE is the count-weighted mean of the bands' absolute gaps, so the
    table has to reproduce it exactly, not approximately.
    """
    from better_bettor.paper import calibration_bins, calibration_error

    observations = [
        (0.9, Result.WON), (0.9, Result.WON), (0.9, Result.LOST),
        (0.25, Result.LOST), (0.25, Result.LOST), (0.25, Result.WON),
        (0.55, Result.WON), (0.55, Result.LOST),
        # A void must not enter either side.
        (0.5, Result.VOID),
    ]

    banded = calibration_bins(observations)
    total = sum(band.count for band in banded)

    assert total == 8, "the void is dropped, and only the void"
    assert calibration_error(observations) == pytest.approx(
        sum(band.count / total * abs(band.gap) for band in banded)
    )


def test_a_band_nobody_predicted_in_is_absent_rather_than_zero():
    """Zeros are the values of perfect calibration on no evidence."""
    from better_bettor.paper import calibration_bins

    banded = calibration_bins([(0.25, Result.WON)])
    assert [b.count for b in banded] == [1]
    assert banded[0].low == pytest.approx(0.2)


def test_calibration_over_nothing_is_unmeasurable_not_perfect():
    from better_bettor.paper import calibration_bins, calibration_error

    assert calibration_bins([]) == []
    assert calibration_error([]) is None
    # Voids only is still nothing measured, not zero error.
    assert calibration_error([(0.5, Result.VOID)]) is None


def test_one_definition_of_a_real_wager_across_every_reader_of_money():
    """There were three filters and they disagreed about voids.

    `gate.ledger_from` had it right and said why: "a returned stake is not a
    resolved wager, and Section 12 keeps it as a distinct settlement state
    precisely so it does not get averaged into one". `status` and
    `dashboard._standing` filtered on stake alone, so a void put its stake in
    the denominator and nothing in the numerator.

    Ten bets returning +2 units alongside ten voids read +20.0% at the gate and
    +10.0% in the other two - one market, one screen, and the gate is the side
    that promotes.
    """
    import inspect

    from better_bettor import dashboard, gate, status
    from better_bettor.paper import staked_wagers

    rows = (
        [{"stake": 1.0, "result": Result.WON.value}] * 3
        + [{"stake": 1.0, "result": Result.VOID.value}] * 2
        + [{"stake": 0.0, "result": Result.LOST.value}] * 4
    )
    kept = staked_wagers(rows)
    assert len(kept) == 3, "a void is not a wager, and a shadow row is not a bet"

    # Every reader of money goes through it, so they cannot drift apart again.
    for module in (gate, status, dashboard):
        source = inspect.getsource(module)
        assert "staked_wagers(" in source, module.__name__
        assert 'float(row["stake"]) > 0 and' not in source, module.__name__
        assert 'float(r["stake"]) > 0 and' not in source, module.__name__
