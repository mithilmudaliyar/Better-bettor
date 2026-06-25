"""Closing-line value measurement (Section 19).

CLV is the promotion gate's primary criterion, so the ways it can lie matter
more than the number it prints. These tests pin the ones that would matter: an
unmeasurable CLV must not read as a passing one, the drift must be compared
against the vig it was taken across, and the model must never be allowed to see
the closing price it is being graded against.
"""

import math
import random
from datetime import UTC, datetime, timedelta

from better_bettor.backtest import KICKOFF_ONLY_PREFIXES, _feature_names
from better_bettor.clv import ClvReport, collect, measure, render, report_for
from better_bettor.features import FeatureRow

START = datetime(2020, 1, 1, 15, 0, tzinfo=UTC)


def rows(n=600, *, seed=0, drift_follows_edge=False):
    """Feature rows with a benchmark open, a close, and the drift between them.

    `drift_follows_edge` makes the line move toward whichever outcome the open
    underpriced relative to the truth - the shape a market with real
    closing-line value would produce.
    """
    rng = random.Random(seed)
    out = []
    for i in range(n):
        home, draw = rng.uniform(0.2, 0.6), rng.uniform(0.15, 0.3)
        away = max(1.0 - home - draw, 0.05)
        total = home + draw + away
        probs = [home / total, draw / total, away / total]
        label = rng.choices("HDA", weights=probs)[0]
        features = {
            "elo_diff": (probs[0] - probs[2]) * 400,
            "form_points_home": rng.uniform(0, 3),
            "form_points_away": rng.uniform(0, 3),
            "market_overround_open": 0.05,
        }
        for name, value in zip(("home", "draw", "away"), probs, strict=True):
            # The benchmark book opens a little away from the truth; the close
            # either drifts back toward it or wanders at random.
            offset = rng.uniform(-0.06, 0.06)
            features[f"market_prob_{name}"] = value - offset
            features[f"closing_prob_{name}_at_kickoff"] = value
            features[f"drift_{name}_open_to_close"] = (
                offset if drift_follows_edge else rng.uniform(-0.05, 0.05)
            )
        out.append(
            FeatureRow(
                event_key=f"epl:{i:05d}",
                league_key="epl",
                kickoff=START + timedelta(days=i),
                home_team="A",
                away_team="B",
                features=features,
                label=label,
            )
        )
    return out


# --------------------------------------------------------------------------
# The arithmetic
# --------------------------------------------------------------------------


def test_a_line_that_moves_toward_our_picks_scores_positive_drift():
    # Arrange: every pick is followed by the line moving our way.
    edges = [0.10, 0.08, 0.06, 0.05]
    drifts = [0.03, 0.02, 0.04, 0.01]

    # Act
    correlation, mean_drift, beat_rate, _sd, picks = measure(edges, drifts)

    # Assert
    assert picks == 4
    assert mean_drift > 0
    assert beat_rate == 1.0
    assert correlation is not None


def test_a_line_that_moves_away_scores_negative_drift():
    correlation, mean_drift, beat_rate, _sd, picks = measure(
        [0.10, 0.08, 0.06, 0.05], [-0.03, -0.02, -0.04, -0.01]
    )
    assert picks == 4
    assert mean_drift < 0
    assert beat_rate == 0.0
    assert correlation is not None


def test_no_outcome_above_the_threshold_is_reported_as_nothing_not_as_zero():
    # Every edge is below the bar, so there are no picks to grade. Reporting
    # 0.0 here would read as "measured, and it was zero".
    _corr, mean_drift, beat_rate, sd, picks = measure([0.001, 0.002], [0.5, -0.5])
    assert picks == 0
    assert mean_drift is None
    assert beat_rate is None
    assert sd is None


def test_a_constant_series_has_no_correlation_rather_than_a_nan():
    # numpy returns nan for a zero-variance input, and `nan > threshold` is
    # silently False - a failure that looks like a finding.
    correlation, *_ = measure([0.05, 0.05, 0.05], [0.01, 0.02, 0.03])
    assert correlation is None


def test_too_few_observations_measures_nothing():
    assert measure([0.05], [0.01]) == (None, None, None, None, 0)
    assert measure([], []) == (None, None, None, None, 0)


def test_mismatched_lengths_measure_nothing_rather_than_truncating():
    assert measure([0.05, 0.06, 0.07], [0.01]) == (None, None, None, None, 0)


# --------------------------------------------------------------------------
# Section 4: an absent measurement is never a passing one
# --------------------------------------------------------------------------


def test_an_unmeasurable_report_says_so_and_names_the_stricter_bar():
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=0,
        picks=0,
        correlation=None,
        mean_drift_on_picks=None,
        beat_rate=None,
        drift_sd=None,
    )
    assert not report.measurable
    text = render(report)
    assert "not measurable" in text
    assert "STRICTER" in text
    # It must not print anything that could be read as a passing CLV.
    assert "excludes zero" not in text


def test_drift_covers_the_vig_is_none_when_either_side_is_unmeasured():
    unmeasured_vig = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=10,
        picks=5,
        correlation=0.1,
        mean_drift_on_picks=0.03,
        beat_rate=0.6,
        drift_sd=0.02,
        vig_per_outcome=None,
    )
    # None, not False: False would read as "we checked, and it does not".
    assert unmeasured_vig.drift_covers_the_vig is None


def test_a_drift_smaller_than_the_vig_does_not_cover_it():
    # 1.5 probability points of drift, taken across a 2-point margin, is a real
    # signal that still loses money.
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=100,
        picks=50,
        correlation=0.2,
        mean_drift_on_picks=0.015,
        beat_rate=0.6,
        drift_sd=0.02,
        vig_per_outcome=0.02,
    )
    assert report.drift_covers_the_vig is False

    generous = ClvReport(**{**report.__dict__, "mean_drift_on_picks": 0.05})
    assert generous.drift_covers_the_vig is True


# --------------------------------------------------------------------------
# The interval, and the search that produced it
# --------------------------------------------------------------------------


def test_correcting_for_the_family_widens_the_interval():
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=400,
        picks=200,
        correlation=0.1,
        mean_drift_on_picks=0.01,
        beat_rate=0.6,
        drift_sd=0.05,
    )
    uncorrected = report.interval(1)
    corrected = report.interval(18)
    assert uncorrected is not None and corrected is not None
    assert corrected[0] < uncorrected[0]
    assert corrected[1] > uncorrected[1]


def test_an_interval_needs_more_than_one_pick():
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=1,
        picks=1,
        correlation=0.1,
        mean_drift_on_picks=0.01,
        beat_rate=1.0,
        drift_sd=None,
    )
    assert report.interval() is None


# --------------------------------------------------------------------------
# No look-ahead: the model never sees the price it is graded against
# --------------------------------------------------------------------------


def test_the_model_is_never_given_the_closing_price_it_is_scored_against():
    sample = rows(10)
    names = _feature_names(sample, False)
    assert names, "the fixture must produce some usable columns"
    assert not [n for n in names if n.startswith(KICKOFF_ONLY_PREFIXES)]
    # And the columns it is scored against genuinely exist on the rows, so the
    # assertion above is about exclusion rather than about an empty dict.
    assert "drift_home_open_to_close" in sample[0].features
    assert "closing_prob_home_at_kickoff" in sample[0].features


def test_one_observation_per_priced_outcome_per_tested_match():
    sample = rows(500)
    edges, drifts, vigs, _blind = collect(sample, folds=2)
    assert len(edges) == len(drifts) == len(vigs)
    assert edges, "the walk-forward must reach a test fold"
    # Three outcomes per match, and only matches after the training minimum.
    assert len(edges) % 3 == 0
    assert len(edges) < 3 * len(sample)


def _with_consensus(rows_, *, priced_from):
    """Give the last rows a cross-book consensus and leave the early ones blank.

    The archive's shape: results from 2005, h2h prices from 2012, totals from
    2019 - so an early walk-forward fold trains on rows where the price column
    has no observed value anywhere.
    """
    out = []
    for i, row in enumerate(rows_):
        features = dict(row.features)
        for name in ("home", "draw", "away"):
            # Present and None before the price era, never absent: that is what
            # `build_features` writes, and `_feature_names` takes the model's
            # columns from the first row - an omitted key would not be a blind
            # column, it would be no column at all.
            features[f"consensus_prob_{name}"] = (
                features[f"market_prob_{name}"] if i >= priced_from else None
            )
        out.append(
            FeatureRow(
                event_key=row.event_key, league_key=row.league_key,
                kickoff=row.kickoff, home_team=row.home_team,
                away_team=row.away_team, features=features, label=row.label,
            )
        )
    return out


def test_edges_from_a_fold_that_never_saw_a_price_are_counted_and_stated():
    """Section 19's PRIMARY criterion, measured partly by a price-blind model.

    sklearn's imputer DROPS a column with no observed value in the training
    window, so the fold predicts off whatever is left while appearing to use a
    price - and `clv` pooled those edges into the interval the gate promotes
    on, saying nothing. `backtest` was taught to report exactly this and `clv`
    was not. Measured on the live archive 2026-08-27: h2h 0 of 4 folds, totals
    **3 of 4 on every one of nine leagues**, carrying 25-35% of the scored
    outcomes.
    """
    # MIN_TRAIN_ROWS is 380, so the first fold trains entirely on
    # rows written before the price era.
    blind_rows = _with_consensus(rows(800), priced_from=500)

    report = report_for(blind_rows, league_key="epl", folds=4)

    assert report.blind.any
    assert 0 < report.blind.outcomes < report.observations
    assert "consensus_prob_home" in report.blind.columns
    out = render(report)
    assert "were scored by a fold whose" in out
    assert "never saw a price" in out


def test_a_measurement_with_nothing_blind_says_nothing_about_it():
    """A clean run must not print "0 outcomes came from a blind model", which
    reads as a caveat rather than as its absence."""
    priced = _with_consensus(rows(600), priced_from=0)

    report = report_for(priced, league_key="epl", folds=4)

    assert not report.blind.any
    assert "never saw a price" not in render(report)


def test_the_vig_is_carried_per_outcome_not_per_match():
    _edges, _drifts, vigs, _blind = collect(rows(500), folds=2)
    measured = [v for v in vigs if not math.isnan(v)]
    assert measured
    # 5% overround shared across the three outcomes of a match odds market.
    assert all(abs(v - 0.05 / 3) < 1e-9 for v in measured)


def test_a_line_that_drifts_toward_the_mispricing_is_detected():
    # A market whose close corrects the open's error is exactly the market a
    # model with CLV would find; the report should see it as positive drift.
    report = report_for(rows(500, drift_follows_edge=True), league_key="epl", folds=2)
    assert report.measurable
    assert report.correlation is not None and report.correlation > 0
    assert report.mean_drift_on_picks is not None and report.mean_drift_on_picks > 0


def test_a_line_that_drifts_at_random_shows_no_closing_line_value():
    report = report_for(rows(500, seed=7), league_key="epl", folds=2)
    assert report.measurable
    bounds = report.interval()
    assert bounds is not None
    low, high = bounds
    assert low < 0 < high, "random drift must not look like an edge"


def test_render_prints_the_vig_the_drift_has_to_clear():
    # A drift that is real but smaller than the margin it was taken across is a
    # losing bet, and the report must not let the interval imply otherwise.
    losing = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=400,
        picks=200,
        correlation=0.3,
        mean_drift_on_picks=0.005,
        beat_rate=0.7,
        drift_sd=0.005,
        vig_per_outcome=0.017,
    )
    text = render(losing)
    assert "excludes zero" in text, "the drift itself is significant here"
    assert "does NOT clear it" in text

    winning = ClvReport(**{**losing.__dict__, "mean_drift_on_picks": 0.05})
    assert "clears it" in render(winning)


def test_render_says_so_when_the_vig_was_never_measured():
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=400,
        picks=200,
        correlation=0.3,
        mean_drift_on_picks=0.05,
        beat_rate=0.7,
        drift_sd=0.005,
        vig_per_outcome=None,
    )
    text = render(report)
    assert "not measured" in text
    assert "clears it" not in text


def test_render_names_the_family_size_it_corrected_for():
    report = report_for(rows(500, drift_follows_edge=True), league_key="epl", folds=2)
    text = render(report, family_size=18)
    assert "corrected for 18" in text
    assert "epl" in text


def test_the_clv_interval_is_corrected_by_default_and_says_so_when_it_is_not():
    """CLV is Section 19's PRIMARY criterion and this defaulted to no correction.

    More quietly than `backtest`, which at least printed a note asking for a
    re-run: `clv`'s renderer added the "corrected for N searched" line only
    when N > 1, so an uncorrected interval was indistinguishable from a
    corrected one. The three leagues whose CLV intervals exclude zero are the
    finding that whole table hangs on.

    `gate` was always right here - it passes its own `family_size_for` - so the
    defect was confined to the standalone command a human runs.
    """
    import argparse
    from unittest.mock import patch

    import pytest

    from better_bettor import clv as clv_module
    from better_bettor.paper import family_size_for
    from better_bettor.registry import load_registry

    captured = {}
    real_parse = argparse.ArgumentParser.parse_args

    def spy(self, args=None, namespace=None):
        captured.update(vars(real_parse(self, args, namespace)))
        raise SystemExit(0)

    with patch.object(argparse.ArgumentParser, "parse_args", spy), pytest.raises(
        SystemExit
    ):
        clv_module.main(["epl"])

    assert captured["family_size"] == family_size_for(load_registry()) > 1


def test_the_drift_is_rendered_in_the_unit_it_claims():
    """It said "probability points" and printed a probability - 100x out.

    The drift is a difference between two probabilities, so +0.00040 is 0.040
    POINTS. CLAUDE.md's prose has always had this right - "the line really does
    move toward these picks, by 0.1 to 0.25 probability points" - while the
    table beside it carries raw probabilities, which is what made the output
    findable at all.

    It is Section 19's PRIMARY criterion, weighed above ROI, and the panel's
    closing sentence compares the drift to the vig - so all three of drift, CI
    and vig move together or none of them can be read against each other.

    Nothing pinned the format, which is exactly why it could be wrong. Same
    lesson `confidence._pp` already produced, in the module that outranks it.
    """
    report = ClvReport(
        league_key="epl",
        market_key="h2h",
        observations=15270,
        correlation=0.0053,
        picks=4181,
        mean_drift_on_picks=0.00040,
        beat_rate=0.522,
        drift_sd=0.02,
        vig_per_outcome=0.00809,
    )

    out = render(report, family_size=27)

    assert "mean drift on picks +0.040pp" in out
    assert "0.00040" not in out, "a raw probability under the word 'points'"
    assert "+0.809pp per outcome" in out
