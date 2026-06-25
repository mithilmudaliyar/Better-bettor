"""Per-market status and the Phase A -> B decision (Sections 11, 18).

Section 18 asks for hit rate, unit ROI and calibration kept apart rather than
blended. These tests pin the denominators, because that is where blending
sneaks in: a hit rate over all predictions including voids, or an ROI over
predictions that never carried a stake, both look like numbers and are not.
"""

from datetime import UTC, datetime, timedelta
from itertools import count

import pytest

from better_bettor.paper import Phase, Result, calibration_error
from better_bettor.status import (
    first_observation_per_outcome,
    render,
    summarize,
)

START = datetime(2026, 1, 1, tzinfo=UTC)


_events = count(1)


def settled(
    probability,
    result,
    *,
    stake=0.0,
    returned=0.0,
    price=2.0,
    event=None,
    outcome="Home",
    market="h2h",
):
    """One settled prediction, on its own fixture unless told otherwise.

    The default is a fresh `event_key` per call because that is what these
    tests mean by "another prediction" - two rows on ONE fixture and outcome are
    the same outcome observed twice, which `summarize` now counts once. Pass
    `event=` explicitly to build that case.
    """
    return {
        "predicted_at": START,
        "event_key": event or f"epl:2026-01-01:home{next(_events)}:away",
        # Production rows always carry it - `settled_predictions` selects
        # `p.market_key` - and omitting it here keyed every fixture on None, so
        # the market half of the outcome identity was exercised by nothing.
        "market_key": market,
        "outcome_name": outcome,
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
    rows = [settled(0.5, "won") for _ in range(100)] + [
        settled(0.5, "lost") for _ in range(100)
    ]
    status = status_of(rows, days=30)
    assert status.assessment.ready
    assert status.assessment.phase is Phase.PAPER


def test_an_uncalibrated_market_is_held_even_with_enough_time_and_volume():
    rows = [settled(0.9, "lost") for _ in range(200)]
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


# --------------------------------------------------------------------------
# One outcome observed many times is one observation (Section 11)
# --------------------------------------------------------------------------


def test_one_outcome_seen_at_several_prices_counts_once_toward_phase_a():
    """`predict` re-logs an outcome whenever its price moves, on purpose.

    The idempotency key includes the price, so the row count is not the
    observation count - and the gap between them is a function of how often the
    loop ticks. Counting rows would let a market clear Phase A's 200-resolved
    bar by being polled more often rather than by observing more, which is the
    defect the idempotency fix was meant to close and closed only for an
    unchanged board.
    """
    same = "epl:2026-01-01:fulham:chelsea"
    rows = [settled(0.6, "won", price=p, event=same) for p in (2.0, 2.1, 2.2, 2.3)]

    status = status_of(rows)

    assert status.settled == 1
    assert status.assessment.resolved == 1


def test_two_fixtures_are_still_two_observations():
    status = status_of([settled(0.6, "won"), settled(0.6, "lost")])

    assert status.settled == 2


def test_outcomes_on_one_fixture_are_separate_observations():
    """Home and Away on one match are two predictions, not one seen twice."""
    same = "epl:2026-01-01:fulham:chelsea"
    rows = [
        settled(0.6, "won", event=same, outcome="Home"),
        settled(0.3, "lost", event=same, outcome="Away"),
    ]

    assert status_of(rows).settled == 2


def test_roi_still_counts_every_staked_row():
    """Deduping observations must not dedupe BETS.

    Two stakes on one outcome at two prices are two bets with two outcomes for
    the bankroll, not one bet observed twice. Calibration and ROI part company
    here, which is exactly the separation Section 18 asks for.
    """
    same = "epl:2026-01-01:fulham:chelsea"
    rows = [
        settled(0.6, "won", stake=10.0, returned=20.0, price=2.0, event=same),
        settled(0.6, "won", stake=10.0, returned=25.0, price=2.5, event=same),
    ]

    status = status_of(rows, phase=Phase.PAPER)

    assert status.settled == 1  # one outcome observed
    assert status.staked_bets == 2  # two real bets
    assert status.roi == pytest.approx((45.0 - 20.0) / 20.0)


def test_the_last_observation_of_each_outcome_is_reported_beside_the_first():
    """Phase A grades the first; the gap says how much the model moved.

    Coventry City's Draw went 0.639 -> 0.267 on one fixture the moment the
    current-season backfill gave a promoted club its history, against a market
    that moved 0.003 - and Phase A grades the 0.639. Across the live ledger,
    7.2% of consecutive observation pairs moved the model by 5+ probability
    points while the market's median move on those pairs was 0.23 of a point.
    Without both numbers, a market held back by calibration cannot be told
    apart from one that has already been repaired.
    """
    fixture = "epl:2026-01-01:coventrycity:hullcity"
    early = settled(0.90, Result.LOST.value, event=fixture)
    late = settled(0.10, Result.LOST.value, event=fixture)

    status = status_of([early, late])

    assert status.settled == 1, "still one observation, not two"
    assert status.calibration_error is not None
    assert status.calibration_error_latest is not None
    assert status.calibration_error > status.calibration_error_latest, (
        "0.90 on a loss is worse calibrated than 0.10 on a loss"
    )


def test_two_markets_sharing_an_outcome_name_on_one_fixture_stay_two_observations():
    """The half of the outcome identity nothing was exercising.

    `first_observation_per_outcome` keys on (event, market, outcome) and its
    docstring says why: `dashboard`'s calibration curve pools every market, and
    a fixture carrying the same outcome name in two of them would have one of
    the two predictions dropped - a collapse that "would look exactly like
    correct deduplication", which is the one failure with no reader.

    It used `row.get("market_key")`, and no fixture in this file supplied the
    column, so every row keyed on None and the market dimension was tested by
    nothing. Subscript now, so a source that omits it raises instead.
    """
    fixture = "epl:2026-01-01:home:away"
    rows = [
        settled(0.5, Result.WON, event=fixture, outcome="Over", market="h2h"),
        settled(0.5, Result.LOST, event=fixture, outcome="Over", market="totals"),
    ]

    observed = first_observation_per_outcome(rows)

    assert len(observed) == 2
    assert {row["market_key"] for row in observed} == {"h2h", "totals"}


def test_a_row_without_a_market_key_raises_rather_than_collapsing_markets():
    """A plausible number from a missing column is worse than an error."""
    rows = [{"event_key": "e", "outcome_name": "Home", "predicted_at": START}]

    with pytest.raises(KeyError, match="market_key"):
        first_observation_per_outcome(rows)
