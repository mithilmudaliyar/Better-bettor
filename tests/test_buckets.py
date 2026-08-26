"""Odds-bucket performance and its calibration check (Section 14).

The table exists because aggregates hide things, so these tests are mostly about
the hiding: a bucket that cancels another out in the aggregate, a bet that falls
outside every band, and a sample too small to have revealed a problem reporting
a number as though it had.
"""

import itertools
import math

import pytest

from better_bettor.buckets import (
    DEFAULT_BUCKETS,
    MIN_BUCKET_SAMPLE,
    Bet,
    BucketStats,
    bets_from_paper,
    bucket_for,
    render,
    summarize,
)


def bets(n, price, probability, win_rate):
    """`n` bets at one price, of which `win_rate` share won."""
    wins = round(n * win_rate)
    return [Bet(price, probability, i < wins) for i in range(n)]


def stats_for(bets_list):
    return {s.name: s for s in summarize(bets_list)[0]}


# --------------------------------------------------------------------------
# Which bucket a price lands in
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (1.20, "heavy favourite"),
        (1.50, "moderate favourite"),  # half-open bands, low inclusive
        (1.90, "pick'em"),
        (2.30, "moderate underdog"),
        (4.00, "longshot"),
        (51.0, "longshot"),
    ],
)
def test_a_price_lands_in_exactly_one_bucket(price, expected):
    assert bucket_for(price) == expected


def test_the_bands_are_contiguous_and_do_not_overlap():
    # Otherwise a price is either double-counted or silently dropped, and both
    # produce a table describing a strategy nobody ran.
    for (_, _, high), (_, low, _) in itertools.pairwise(DEFAULT_BUCKETS):
        assert high == low
    assert DEFAULT_BUCKETS[-1][2] == math.inf


def test_a_price_outside_every_band_is_none_rather_than_the_nearest():
    # A price below the first boundary is not a heavy favourite. Absorbing it
    # would hide a gap in the configuration.
    assert bucket_for(0.95) is None


def test_uncovered_bets_are_counted_not_silently_dropped():
    _stats, uncovered = summarize([Bet(0.5, 0.9, True), Bet(2.0, 0.5, False)])
    assert uncovered == 1


# --------------------------------------------------------------------------
# The calibration check, which is the point
# --------------------------------------------------------------------------


def test_a_bucket_whose_win_rate_matches_its_claim_is_calibrated():
    s = stats_for(bets(200, 2.00, 0.50, 0.50))["pick'em"]
    assert s.calibration_gap == pytest.approx(0.0, abs=1e-9)
    assert s.label == "calibrated"


def test_a_bucket_the_model_was_too_optimistic_about_says_so():
    # Claimed 60%, won 40%.
    s = stats_for(bets(200, 2.00, 0.60, 0.40))["pick'em"]
    assert s.calibration_gap == pytest.approx(-0.20)
    assert s.label == "model too optimistic"


def test_a_bucket_the_model_was_too_pessimistic_about_says_so():
    s = stats_for(bets(200, 2.00, 0.40, 0.60))["pick'em"]
    assert s.calibration_gap == pytest.approx(0.20)
    assert s.label == "model too pessimistic"


def test_opposite_errors_cancel_in_the_aggregate_and_survive_in_the_table():
    """The reason Section 14 wants this broken out rather than aggregated.

    One bucket is 20 points optimistic and another 20 points pessimistic. Pooled
    they look perfectly calibrated; separated, both are visibly wrong.
    """
    sample = bets(200, 1.30, 0.80, 0.60) + bets(200, 5.00, 0.20, 0.40)
    pooled_predicted = sum(b.predicted_probability for b in sample) / len(sample)
    pooled_actual = sum(1 for b in sample if b.won) / len(sample)
    assert pooled_actual == pytest.approx(pooled_predicted, abs=1e-9)

    table = stats_for(sample)
    assert table["heavy favourite"].label == "model too optimistic"
    assert table["longshot"].label == "model too pessimistic"


def test_calibration_is_none_rather_than_zero_when_a_bucket_is_empty():
    # 0.0 would read as perfect calibration on no evidence.
    s = stats_for(bets(10, 2.00, 0.5, 0.5))["longshot"]
    assert s.bets == 0
    assert s.calibration_gap is None
    assert s.win_rate is None
    assert s.roi is None
    assert s.label == "no bets in this bucket"


# --------------------------------------------------------------------------
# Sample size, which is what Section 15 leans on
# --------------------------------------------------------------------------


def test_a_thin_bucket_is_flagged_rather_than_scored():
    s = stats_for(bets(MIN_BUCKET_SAMPLE - 1, 2.00, 0.99, 0.0))["pick'em"]
    assert not s.trustworthy
    # It is wildly miscalibrated, and still must not be labelled as a finding.
    assert "insufficient sample" in s.label


def test_a_bucket_at_the_minimum_is_trustworthy():
    s = stats_for(bets(MIN_BUCKET_SAMPLE, 2.00, 0.50, 0.50))["pick'em"]
    assert s.trustworthy


# --------------------------------------------------------------------------
# ROI
# --------------------------------------------------------------------------


def test_roi_is_flat_stake_so_it_matches_the_backtest():
    # 100 bets at 2.00, half won: 100 staked, 100 returned, ROI 0.
    s = stats_for(bets(100, 2.00, 0.50, 0.50))["pick'em"]
    assert s.staked == 100.0
    assert s.returned == pytest.approx(100.0)
    assert s.roi == pytest.approx(0.0)


def test_a_longshot_bucket_can_carry_the_whole_return():
    s = stats_for(bets(100, 5.00, 0.25, 0.30))["longshot"]
    assert s.roi == pytest.approx(0.5)  # 30 wins x 5.00 = 150 on 100 staked


# --------------------------------------------------------------------------
# Reading the paper ledger
# --------------------------------------------------------------------------


def paper_row(**over):
    base = dict(
        odds_at_prediction=2.0,
        predicted_probability=0.55,
        stake=1.0,
        result="won",
    )
    return {**base, **over}


def test_zero_stake_observations_are_not_bets():
    # Phase A logs every outcome at stake 0. A bucket ROI over those would
    # divide by a stake nobody risked.
    assert bets_from_paper([paper_row(stake=0.0)]) == []


def test_voids_are_not_resolved_bets():
    assert bets_from_paper([paper_row(result="void")]) == []


def test_a_settled_stake_becomes_a_bet_at_the_price_it_was_struck_at():
    [bet] = bets_from_paper([paper_row(odds_at_prediction=3.4, result="lost")])
    assert bet.price == 3.4
    assert not bet.won


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def test_the_report_names_which_source_it_read():
    # The paper ledger and the archive walk-forward are different things, and a
    # reader must not have to assume which produced the table.
    text = render(
        summarize(bets(200, 2.0, 0.5, 0.5))[0],
        league_key="epl",
        market_key="h2h",
        source="the live paper ledger",
    )
    assert "measured on: the live paper ledger" in text


def test_an_empty_table_is_an_absence_not_a_result():
    text = render([], league_key="epl", market_key="h2h", source="the paper ledger")
    assert "absence of settled bets, not a" in text


def test_uncovered_bets_are_reported_in_the_output():
    stats, _ = summarize(bets(200, 2.0, 0.5, 0.5))
    text = render(
        stats, league_key="epl", market_key="h2h", source="archive", uncovered=12
    )
    assert "12 bet(s) fell outside every configured band" in text


def test_miscalibrated_buckets_are_pointed_at_the_overfit_review():
    stats, _ = summarize(bets(200, 2.00, 0.60, 0.40))
    text = render(stats, league_key="epl", market_key="h2h", source="archive")
    assert "Section 10 overfit review" in text
    assert "too optimistic" in text


def test_a_thin_bucket_is_never_listed_as_miscalibrated():
    stats, _ = summarize(bets(MIN_BUCKET_SAMPLE - 1, 2.00, 0.90, 0.10))
    text = render(stats, league_key="epl", market_key="h2h", source="archive")
    assert "below the" in text
    assert "Section 10 overfit review" not in text


def test_a_bucket_with_no_bets_renders_without_inventing_numbers():
    empty = BucketStats(
        name="longshot",
        low=4.0,
        high=math.inf,
        bets=0,
        wins=0,
        staked=0.0,
        returned=0.0,
        predicted_mean=None,
    )
    text = render([empty], league_key="epl", market_key="h2h", source="archive")
    assert "n/a" in text
    assert "0.00%" not in text
