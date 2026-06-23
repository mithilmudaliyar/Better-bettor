"""Walk-forward backtest integrity (Sections 9, 19).

These tests are about the *protocol*, not the score. A backtest that trains on
the future, or that compares a model scored on one set of matches against a
market scored on another, produces a number that looks like evidence and is not.
"""

import itertools
import random
from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import backtest
from better_bettor.backtest import (
    KICKOFF_ONLY_PREFIXES,
    _feature_names,
    _weighted,
    render,
    walk_forward,
)
from better_bettor.features import FeatureRow

START = datetime(2020, 1, 1, 15, 0, tzinfo=UTC)


def rows(n=600, *, priced=True, seed=0, offset=0):
    """Synthetic feature rows whose labels are drawn FROM the market price, so a
    working pipeline lands near the market and a broken one does not."""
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
            "closing_prob_home_at_kickoff": probs[0],
            "drift_home_open_to_close": rng.uniform(-0.05, 0.05),
        }
        for name, value in zip(("home", "draw", "away"), probs, strict=True):
            features[f"market_prob_{name}"] = value if priced else None
        out.append(
            FeatureRow(
                event_key=f"epl:{offset + i:05d}",
                league_key="epl",
                kickoff=START + timedelta(days=i, seconds=offset),
                home_team="A",
                away_team="B",
                features=features,
                label=label,
            )
        )
    return out


# --------------------------------------------------------------------------
# Protocol
# --------------------------------------------------------------------------


def test_folds_are_chronological_and_never_overlap():
    # Expanding window: every fold tests on matches strictly later than the one
    # before it, and no match is tested twice.
    report = walk_forward(rows(), n_folds=4, min_train_rows=200)
    windows = [(f.first_kickoff, f.last_kickoff) for f in report.folds]
    assert windows == sorted(windows)
    for earlier, later in itertools.pairwise(windows):
        assert earlier[1] < later[0]


def test_the_training_window_grows_and_always_precedes_the_test_block():
    report = walk_forward(rows(), n_folds=4, min_train_rows=200)
    train_sizes = [f.train_rows for f in report.folds]
    assert train_sizes == sorted(train_sizes)
    assert train_sizes[0] >= 200


def test_too_little_data_is_reported_rather_than_silently_shrinking_the_window():
    # Quietly reducing the window would produce folds trained on a handful of
    # matches and a confident-looking score built on nothing.
    with pytest.raises(ValueError, match="cannot support"):
        walk_forward(rows(203), n_folds=5, min_train_rows=200)


def test_an_empty_input_raises_rather_than_reporting_a_perfect_score():
    with pytest.raises(ValueError, match="no feature rows"):
        walk_forward([])


# --------------------------------------------------------------------------
# What the model is allowed to see
# --------------------------------------------------------------------------


def test_closing_line_features_are_excluded_by_default():
    report = walk_forward(rows(), n_folds=3, min_train_rows=200)
    assert not any(n.startswith(KICKOFF_ONLY_PREFIXES) for n in report.feature_names)
    assert report.used_kickoff_only_features is False


def test_closing_line_features_are_included_only_when_asked_for():
    report = walk_forward(rows(), n_folds=3, min_train_rows=200, use_kickoff_only_features=True)
    assert any(n.startswith(KICKOFF_ONLY_PREFIXES) for n in report.feature_names)
    assert report.used_kickoff_only_features is True


# --------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------


def test_model_and_market_are_scored_on_the_same_matches():
    # Half the matches carry no price. If the model were scored on all of them
    # while the market was scored on the priced half, the gap would measure
    # which rows each side skipped rather than which one is better.
    mixed = rows(400, seed=1) + rows(400, priced=False, seed=2, offset=50_000)
    report = walk_forward(mixed, n_folds=3, min_train_rows=200)

    assert report.excluded_rows == 400
    assert any(f.priced_rows < f.test_rows for f in report.folds)
    assert report.model_log_loss != report.model_log_loss_all_rows


def test_a_run_with_no_market_prices_at_all_reports_no_measurement():
    # Section 4: not measurable is not the same as measured and failed.
    report = walk_forward(rows(priced=False), n_folds=3, min_train_rows=200)
    assert report.folds == ()
    assert report.market_log_loss is None
    assert report.beats_the_market is None
    assert "not measurable" in render(report)


def test_the_verdict_names_the_market_not_the_uniform_baseline():
    report = walk_forward(rows(), n_folds=3, min_train_rows=200)
    text = render(report)
    assert "de-vigged opening market" in text
    assert "uniform" in text
    assert report.beats_the_market is (report.model_log_loss < report.market_log_loss)


def test_the_model_brier_is_never_shown_without_the_market_brier_beside_it():
    # A Brier alone is uninterpretable in the same way raw accuracy is: it is a
    # proper score only against a baseline. The market's was computed per fold
    # from the start and never aggregated, so the summary showed one of the two.
    report = walk_forward(rows(), n_folds=3, min_train_rows=200)
    assert report.market_brier == pytest.approx(
        _weighted(report.folds, "market_brier")
    )
    assert render(report).count("(Brier ") == 2


def test_a_model_handed_the_market_price_lands_near_it():
    # Labels here are drawn FROM the market probabilities, so a working pipeline
    # should approach the market's score. Landing far off means the estimator is
    # destroying the signal it was given — which is what the gradient-boosted
    # first attempt did on real data.
    report = walk_forward(rows(800), n_folds=4, min_train_rows=200)
    assert report.model_log_loss < report.market_log_loss + 0.10
    assert report.calibration_error < 0.15


# --------------------------------------------------------------------------
# Simulated betting (Section 19 is graded on ROI, not on log loss)
# --------------------------------------------------------------------------


def test_the_roi_interval_reflects_the_spread_of_individual_bets():
    # 400 bets at 4.0 that win a quarter of the time break exactly even. The
    # interval must be wide, because a winner returns +3 and a loser -1: an
    # interval computed from aggregates alone looks tight and would wrongly
    # clear Section 19's "confidence interval excluding zero".
    import numpy as np

    from better_bettor.backtest import BacktestReport, FoldResult, _roi_interval

    n = 400
    wins = n // 4
    profit_sq = wins * 3.0**2 + (n - wins) * 1.0**2
    fold = FoldResult(
        train_rows=0, test_rows=n, priced_rows=n, first_kickoff="", last_kickoff="",
        model_log_loss=0.0, model_brier=0.0, market_log_loss=0.0, market_brier=0.0,
        model_log_loss_all_rows=0.0, calibration_error=0.0, uniform_log_loss=0.0,
        bets=n, staked=float(n), returned=float(wins * 4.0), profit_sq=profit_sq,
    )
    report = BacktestReport(
        league_key="epl", market_key="h2h", folds=(fold,),
        feature_names=(), used_kickoff_only_features=False, excluded_rows=0,
    )
    low, high = _roi_interval(report)

    assert report.roi == pytest.approx(0.0, abs=1e-9)
    assert low < 0 < high
    assert high - low > 0.15, "an interval this narrow would be a false positive"
    assert np.isfinite([low, high]).all()


def test_no_qualifying_selection_reports_no_bets_rather_than_a_zero_return():
    from better_bettor.backtest import _render_roi

    # An edge threshold nothing can clear. "We placed no bets" and "we broke
    # even" are different findings (Section 4).
    report = walk_forward(rows(), n_folds=3, min_train_rows=200, edge_threshold=10.0)
    assert report.bets == 0
    assert report.roi is None
    assert "no bets" in _render_roi(report)


def test_the_payout_price_is_never_fed_to_the_model_as_a_feature():
    # Handing the model the price it will be paid at, to decide whether to bet,
    # is circular.
    from better_bettor.backtest import PAYOUT_PREFIX

    report = walk_forward(rows(), n_folds=3, min_train_rows=200)
    assert not any(n.startswith(PAYOUT_PREFIX) for n in report.feature_names)


# --------------------------------------------------------------------------
# Absences the fold table does not show (Section 4)
# --------------------------------------------------------------------------


def unpriced_prefix(n=600, *, unpriced_until=300):
    """Rows whose market price only starts partway through, as the real archive
    does: match results from 2005, odds from 2012, totals odds from 2019."""
    out = rows(n)
    return [
        FeatureRow(
            event_key=r.event_key,
            league_key=r.league_key,
            kickoff=r.kickoff,
            home_team=r.home_team,
            away_team=r.away_team,
            features={
                k: (None if i < unpriced_until and k.startswith("market_prob_") else v)
                for k, v in r.features.items()
            },
            label=r.label,
        )
        for i, r in enumerate(out)
    ]


def test_a_clean_run_reports_no_absences_at_all():
    report = walk_forward(rows(), n_folds=4, min_train_rows=200)
    assert report.dropped_folds == 0
    assert report.absent_features == ()
    assert "dropped" not in render(report)
    assert "trained WITHOUT" not in render(report)


def test_a_fold_trained_without_a_column_says_so_instead_of_sklearn_muttering():
    # The defect this exists for: a totals model whose only price column was
    # absent from its entire training window scored badly, and the result was
    # read as a fact about the bookmaker. sklearn does warn — to stderr, under a
    # stack trace, on every run — which is how it went unread.
    report = walk_forward(
        unpriced_prefix(unpriced_until=300),
        n_folds=4,
        min_train_rows=200,
        without_features=(),
    )
    absent = dict(report.absent_features)
    assert absent["market_prob_home"] >= 1
    text = render(report)
    assert "trained WITHOUT these columns" in text
    assert "market_prob_home" in text
    assert "An absent column is not a weak one" in text


def test_folds_dropped_for_having_no_market_are_counted_not_swallowed():
    # Asking for four folds and being shown two is a different experiment from
    # the one requested, so the difference is stated rather than inferred from
    # counting rows in the table.
    report = walk_forward(unpriced_prefix(unpriced_until=450), n_folds=4, min_train_rows=200)
    assert report.dropped_folds > 0
    assert len(report.folds) == 4 - report.dropped_folds
    assert f"{report.dropped_folds} fold(s) dropped" in render(report)


def test_a_column_missing_from_the_first_row_is_still_a_column():
    """The model's inputs are the union of every row's keys, not row zero's.

    Taking them from `rows[0]` was correct only because `build_features`
    happens to emit the same key set for every row - true across nine leagues
    and both markets, and asserted nowhere. A feature added for some rows and
    not others would have vanished from the model entirely: not imputed, not
    reported as absent, simply never a column. Silently absent is the one
    outcome with no reader.
    """
    sample = rows(10)
    early = FeatureRow(
        event_key="epl:early",
        league_key="epl",
        kickoff=START,
        home_team="A",
        away_team="B",
        features={"elo_diff": 1.0},
        label="H",
    )

    names = _feature_names([early, *sample], use_kickoff_only=False)

    assert "elo_diff" in names
    assert "form_points_home" in names, "present only in the later rows"


def test_the_multiple_comparisons_correction_is_not_left_to_a_human_to_remember():
    """`--family-size` defaulted to 1, and this command produced every
    published interval in CLAUDE.md.

    `paper.family_size_for`'s own docstring names the flag as the flaw - "a
    number a human has to remember, and the single run where it is forgotten is
    the run that promotes noise" - and the gate was taught to count it from the
    search space while the backtest went on defaulting to no correction. It
    printed a warning, which is a request that someone re-run it rather than a
    correction.

    The failure it exists for already happened once: on the first nine-league
    run, Ligue 1 came back [-9.29%, -0.02%], an interval excluding zero on the
    LOSING side. That is what an accident looks like when it lands on the wrong
    tail; had it landed on the right one it would have looked like an edge.
    """
    import argparse
    from unittest.mock import patch

    from better_bettor import backtest as backtest_module
    from better_bettor.paper import family_size_for
    from better_bettor.registry import load_registry

    expected = family_size_for(load_registry())
    assert expected > 1, "a one-combination search needs no correction"

    captured = {}
    real_parse = argparse.ArgumentParser.parse_args

    def spy(self, args=None, namespace=None):
        parsed = real_parse(self, args, namespace)
        captured.update(vars(parsed))
        raise SystemExit(0)

    with patch.object(argparse.ArgumentParser, "parse_args", spy), pytest.raises(
        SystemExit
    ):
        backtest_module.main(["epl"])

    assert captured["family_size"] == expected

    # The flag still overrides, for a deliberately narrower search.
    captured.clear()
    with patch.object(argparse.ArgumentParser, "parse_args", spy), pytest.raises(
        SystemExit
    ):
        backtest_module.main(["epl", "--family-size", "3"])
    assert captured["family_size"] == 3


def test_only_the_warning_we_replaced_is_silenced():
    """A blanket filter would swallow the NEXT warning, which nobody has read.

    `backtest` and `clv` report the all-NaN-column condition themselves -
    naming the columns, the fold count and the share of outcomes affected,
    which the raw warning does none of - so the raw one is duplicate noise on
    a channel this project has made a real finding by reading. Everything else
    must still reach it.
    """
    import warnings as w

    with w.catch_warnings(record=True) as seen:
        w.simplefilter("always")
        # The guard is innermost on purpose: `simplefilter` resets the filter
        # list, so recording from inside it would wipe the suppression and the
        # test would pass by never exercising it.
        with backtest.reported_blind_columns():
            w.warn(
                "Skipping features without any observed values: [0 1]",
                UserWarning,
                stacklevel=1,
            )
            w.warn("something nobody has read yet", UserWarning, stacklevel=1)

    assert [str(x.message) for x in seen] == ["something nobody has read yet"]
