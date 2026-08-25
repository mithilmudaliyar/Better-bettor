"""Settlement: three states, and the difference between them (Section 12).

The expensive bug here is not a crash. It is a void quietly counted as a loss,
or an unplayed match settled as one — both of which produce a plausible number
that is wrong, and neither of which raises.
"""

import pytest

from better_bettor.features import ASIAN_HANDICAP, MARKETS, MATCH_ODDS, TOTALS
from better_bettor.paper import Result
from better_bettor.settle import outcome_won, settle_prediction

H2H = MARKETS[MATCH_ODDS]
OU = MARKETS[TOTALS]


def prediction(**over):
    base = dict(
        id=1,
        outcome_name="Home",
        stake=10.0,
        odds_at_prediction=2.0,
        home_goals=2,
        away_goals=1,
        status="finished",
    )
    return {**base, **over}


@pytest.mark.parametrize(
    ("outcome", "home_goals", "away_goals", "expected"),
    [
        ("Home", 2, 1, True),
        ("Home", 1, 1, False),
        ("Draw", 1, 1, True),
        ("Away", 0, 3, True),
        ("Away", 3, 0, False),
    ],
)
def test_match_odds_settle_against_the_score(outcome, home_goals, away_goals, expected):
    assert outcome_won(H2H, outcome, home_goals, away_goals) is expected


def test_totals_settle_against_the_line_the_market_defines():
    assert outcome_won(OU, "Over", 2, 1) is True
    assert outcome_won(OU, "Under", 1, 1) is True
    assert outcome_won(OU, "Over", 1, 1) is False


def test_a_winner_returns_stake_times_price():
    settlement = settle_prediction(prediction(), definition=H2H)
    assert settlement.result is Result.WON
    assert settlement.returned == 20.0


def test_a_loser_returns_nothing():
    settlement = settle_prediction(
        prediction(home_goals=0, away_goals=1), definition=H2H
    )
    assert settlement.result is Result.LOST
    assert settlement.returned == 0.0


@pytest.mark.parametrize("status", ["postponed", "abandoned", "cancelled"])
def test_a_fixture_that_will_not_be_played_voids_and_returns_the_stake(status):
    settlement = settle_prediction(
        prediction(status=status, home_goals=None, away_goals=None), definition=H2H
    )
    assert settlement.result is Result.VOID
    assert settlement.returned == 10.0


def test_a_void_beats_a_score_that_somehow_exists_for_an_abandoned_match():
    """An abandoned match may carry a partial score. It is still void — the
    result did not stand, and settling on it would pay out on a match that
    never finished."""
    settlement = settle_prediction(
        prediction(status="abandoned", home_goals=1, away_goals=0), definition=H2H
    )
    assert settlement.result is Result.VOID


def test_an_unplayed_match_is_not_settleable_and_is_not_a_void():
    assert (
        settle_prediction(
            prediction(home_goals=None, away_goals=None, status="scheduled"),
            definition=H2H,
        )
        is None
    ), "a missing result is 'wait', never a positive statement that it voided"


def test_a_played_match_the_archive_has_not_published_stays_open():
    assert (
        settle_prediction(
            prediction(home_goals=None, away_goals=None, status="finished"),
            definition=H2H,
        )
        is None
    )


def test_a_zero_stake_shadow_prediction_settles_through_the_same_path():
    """Phase A rows are structurally settled bets with a stake of zero, which is
    why the calibration machinery never has to special-case them."""
    settlement = settle_prediction(prediction(stake=0.0), definition=H2H)
    assert settlement.result is Result.WON
    assert settlement.returned == 0.0


# --------------------------------------------------------------------------
# A per-fixture line is not optional (Section 12)
# --------------------------------------------------------------------------

AH = MARKETS[ASIAN_HANDICAP]


def test_a_handicap_will_not_settle_without_the_line_it_was_struck_at():
    # The trap this guard exists for: `label_for` returns None for a line it
    # cannot label, and a missing line used to compare against None, miss, and
    # settle the bet as a LOSS. A wrong payout with nothing raised anywhere.
    with pytest.raises(ValueError, match="per-fixture line"):
        outcome_won(AH, "Home", 2, 1)


@pytest.mark.parametrize("point", [0.0, -1.0, -0.25, 0.75])
def test_a_handicap_that_pushes_or_splits_refuses_to_settle(point):
    with pytest.raises(ValueError, match="two states"):
        outcome_won(AH, "Home", 2, 1, point)


def test_a_half_line_handicap_settles_both_sides_consistently():
    # 2-1 with the home team giving 1.5 goals: the handicap loses.
    assert outcome_won(AH, "Home", 2, 1, -1.5) is False
    assert outcome_won(AH, "Away", 2, 1, -1.5) is True
    assert outcome_won(AH, "Home", 2, 1, -0.5) is True
    assert outcome_won(AH, "Away", 2, 1, -0.5) is False
