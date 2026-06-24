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
    CALIBRATION_Z,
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
    text = render(
        stats,
        league_key="epl",
        market_key="h2h",
        source="archive",
        calibration=stats,
    )
    assert "Section 10 overfit review" in text
    assert "too optimistic" in text


def test_the_overfit_review_is_never_reached_from_the_backed_sample_alone():
    """The routing was firing on a statistic that cannot be anything else.

    The main table buckets outcomes the STRATEGY BACKED, and backing an
    outcome means the model was above the market on it - so the sample is
    selected on the model's positive noise and its calibration gap is negative
    by construction, for any model, including a perfectly calibrated one.

    epl h2h reported "model too optimistic" on all five bands and sent all five
    to the Section 10 overfit review. Measured on every priced outcome instead,
    the sign FLIPS on three of them:

        heavy favourite    -4.42%  ->  +2.89%   (n = 1,537)
        moderate favourite -3.66%  ->  +2.34%   (n = 2,066)
        moderate underdog  -7.46%  ->  -0.70%   (n = 9,550)
        longshot           -6.64%  ->  -0.53%   (n = 7,236)

    The model is slightly PESSIMISTIC on favourites and within a point on the
    two largest buckets. CLAUDE.md already recorded the mechanism, about this
    same selection rule: "the bets are a sample of the model's largest positive
    errors - and the market being right in that sample is the finding."
    """
    stats, _ = summarize(bets(200, 2.00, 0.60, 0.40))
    text = render(stats, league_key="epl", market_key="h2h", source="archive")

    assert "Section 10 overfit review" not in text
    assert "Calibration is NOT graded here" in text
    assert "selected on the model's positive noise" in text


def test_the_unbacked_outcomes_are_kept_only_when_asked_for():
    """They are not bets and must never reach a win rate or an ROI."""
    from better_bettor.buckets import Bet

    backed = Bet(price=2.0, predicted_probability=0.6, won=True)
    assert backed.selected, "a Bet handed in from anywhere else is a real bet"

    passed_over = Bet(
        price=2.0, predicted_probability=0.1, won=False, selected=False
    )
    assert not passed_over.selected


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


def test_a_gap_is_only_a_miscalibration_once_it_clears_its_own_noise():
    """A flat threshold, in the one project that Bonferroni-corrects everything.

    The label compared the gap to a flat 2% behind a 100-bet floor. At n=100
    and p=0.5 the binomial standard error IS 5%, so a 2% gap there is 0.4 sigma
    and was being reported as "model too optimistic" - and then routed to the
    Section 10 overfit review, the place this project keeps for real findings.

    Every other gate here reasons in error bars: `backtest --family-size`,
    `champion`'s paired bootstrap, Section 19's interval excluding zero.

    Measured effect on the archive: epl, la_liga and serie_a went from 15 of 15
    bands flagged to 3, and those three disagree in SIGN across the leagues -
    which is what a 5-band-corrected 95% bar looks like over fifteen tests.
    """
    # 4 points of gap, at a sample that cannot resolve 4 points.
    small = stats_for(bets(100, 2.00, 0.50, 0.54))["pick'em"]
    assert small.calibration_gap == pytest.approx(0.04)
    assert "within noise" in small.label
    assert abs(small.calibration_z) < CALIBRATION_Z

    # The same gap, at a sample that can.
    large = stats_for(bets(10_000, 2.00, 0.50, 0.54))["pick'em"]
    assert large.calibration_gap == pytest.approx(0.04)
    assert large.label == "model too pessimistic"
    assert abs(large.calibration_z) > CALIBRATION_Z


def test_a_gap_that_cannot_be_tested_blocks_the_label_as_a_failed_test_does():
    """None is not False, for the reason `Criterion.met` already carries.

    An observed rate pinned at 0 or 1 has a binomial standard error of zero, so
    there is no z to compare - and an unmeasurable gap must not be promoted to
    a finding just because it is large.
    """
    never = stats_for(bets(500, 2.00, 0.50, 0.0))["pick'em"]
    assert never.calibration_gap == pytest.approx(-0.50)
    assert never.calibration_z is None
    assert "within noise" in never.label
    assert "too optimistic" not in never.label

    always = stats_for(bets(500, 2.00, 0.50, 1.0))["pick'em"]
    assert always.calibration_z is None
    assert "too pessimistic" not in always.label


def test_a_small_gap_is_still_called_calibrated_without_a_significance_test():
    """The tolerance comes first and short-circuits: a gap inside it is not
    worth testing, and a 0.1% gap on a million rows is significant and
    uninteresting."""
    tiny = stats_for(bets(10_000, 2.00, 0.50, 0.505))["pick'em"]
    assert tiny.label == "calibrated"


def test_a_calibration_gap_is_rendered_in_points_and_an_roi_in_per_cent():
    """Two quantities, two units, one table.

    A calibration gap is observed rate MINUS claimed rate - a difference
    between two probabilities. `-4.42%` invites a reader to take it for a
    relative error of four per cent rather than four points, on the table
    Section 14 uses to decide whether a price band behaves as the model says.
    ROI beside it is profit over stake and a percentage is exactly what it is.

    `confidence._pp` already existed and its own docstring says "every render
    site dropped it" - this was a render site in another file, so the helper
    moved to `odds`, which both can reach without closing a cycle.
    """
    stats, _ = summarize(bets(200, 2.00, 0.60, 0.40))
    text = render(
        stats, league_key="epl", market_key="h2h", source="archive", calibration=stats
    )
    assert "-20.00pp" in text, "the gap is points"
    assert "%" in text, "the ROI beside it is still a percentage"


def test_the_backed_table_makes_no_calibration_claim_in_its_note_column():
    """The column that gave the defect away.

    It carried the calibration verdict, so it read "model too optimistic" on
    every band of every league - the note is about the sample now, and blank
    when the sample is fine, because inventing a sentence to fill a column is
    how the verdict got there.
    """
    stats, _ = summarize(bets(200, 2.00, 0.60, 0.40))
    assert stats[0].sample_note == "no bets in this bucket"
    healthy = next(s for s in stats if s.bets)
    assert healthy.sample_note == ""
    assert "too optimistic" in healthy.label, "the verdict still exists, elsewhere"


def test_the_paper_sample_separates_the_stake_from_the_observation():
    """A stake IS the selection, and Phase A logs every outcome at stake zero.

    So the ledger already holds the unselected sample the calibration half
    needs - it just was not being asked for. Verified live: epl/h2h reported
    20 outcomes where `status` reported 6 settled, until the rows were
    collapsed to observations as every other panel already does.
    """
    rows = [
        {
            "odds_at_prediction": 2.0,
            "predicted_probability": 0.5,
            "result": "won",
            "stake": 1.0,
        },
        {
            "odds_at_prediction": 2.0,
            "predicted_probability": 0.5,
            "result": "lost",
            "stake": 0.0,
        },
    ]
    assert len(bets_from_paper(rows)) == 1, "an unstaked row is not a bet"

    every = bets_from_paper(rows, include_unbacked=True)
    assert len(every) == 2
    assert [b.selected for b in every] == [True, False]


def test_the_archive_table_says_which_population_it_counted():
    """7,888 here against the backtest's 5,205, on one league and one market.

    `backtest._simulate` is handed `probs[priced]` - only rows the BENCHMARK
    book priced for every outcome - because it owes a like-for-like comparison
    to that book, and it drops whole folds for the same reason. Section 14 owes
    no baseline, so it keeps every row with a best available price.

    Neither is wrong and `bets_from_archive` used to claim they were the same
    number. Without the note they read as one metric with two values, which is
    the disagreement the dashboard's own docstring says must never appear.
    """
    stats, uncovered = summarize(
        [
            Bet(price=2.0, predicted_probability=0.6, won=True),
            Bet(price=5.0, predicted_probability=0.3, won=False),
        ]
    )

    archive = render(
        stats,
        league_key="epl",
        market_key="h2h",
        source="the archive walk-forward (7990 matches)",
        uncovered=uncovered,
    )
    ledger = render(
        stats, league_key="epl", market_key="h2h", source="paper ledger", uncovered=uncovered
    )

    assert "BENCHMARK book priced" in archive
    assert "BENCHMARK book priced" not in ledger, (
        "the paper ledger has no benchmark restriction to differ from"
    )
