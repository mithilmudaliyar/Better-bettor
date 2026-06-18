"""How much weight the model deserves against the market (Section 9).

The measurement is deliberately generous to the model - the weight is chosen on
the very rows it is scored on - so these tests are mostly about keeping that
generosity from turning into a false positive, and about the two ways a zero
could be reported dishonestly: as an absent measurement, or as a tie broken the
wrong way.
"""

import random
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from better_bettor.blend import (
    BlendResult,
    best_weight,
    collect,
    log_loss,
    measure,
    render_summary,
)
from better_bettor.features import FeatureRow

START = datetime(2020, 1, 1, 15, 0, tzinfo=UTC)


def rows(n=600, *, seed=0, model_sees_truth=False, priced=True):
    """Feature rows whose labels come from a true probability the MARKET prices
    accurately.

    With `model_sees_truth` the row carries a feature revealing the true
    probability, so a fitted model genuinely knows something the (deliberately
    blurred) market price does not - the only case where a blend weight above
    zero is the correct answer.
    """
    rng = random.Random(seed)
    out = []
    for i in range(n):
        home, draw = rng.uniform(0.2, 0.6), rng.uniform(0.15, 0.3)
        away = max(1.0 - home - draw, 0.05)
        total = home + draw + away
        truth = [home / total, draw / total, away / total]
        label = rng.choices("HDA", weights=truth)[0]

        features = {"noise": rng.uniform(0, 1)}
        if model_sees_truth:
            features["truth_home"] = truth[0]
            features["truth_away"] = truth[2]
        for name, value in zip(("home", "draw", "away"), truth, strict=True):
            if not priced:
                features[f"market_prob_{name}"] = None
            elif model_sees_truth:
                # A market blurred toward a uniform guess: still a reasonable
                # price, but leaving room for a model that knows more.
                features[f"market_prob_{name}"] = 0.5 * value + 0.5 / 3
            else:
                features[f"market_prob_{name}"] = value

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


def test_log_loss_renormalises_so_a_bigger_number_is_not_a_better_score():
    actual = np.array([0, 1])
    honest = np.array([[0.5, 0.5], [0.5, 0.5]])
    inflated = np.array([[5.0, 5.0], [5.0, 5.0]])
    assert log_loss(inflated, actual) == pytest.approx(log_loss(honest, actual))


def test_a_model_that_is_simply_right_earns_all_the_weight():
    actual = np.array([0, 0, 1, 1])
    perfect = np.array([[0.99, 0.01], [0.99, 0.01], [0.01, 0.99], [0.01, 0.99]])
    useless = np.array([[0.5, 0.5]] * 4)
    weight, _ = best_weight(perfect, useless, actual)
    assert weight == pytest.approx(1.0)


def test_a_model_that_is_simply_wrong_earns_none():
    actual = np.array([0, 0, 1, 1])
    backwards = np.array([[0.01, 0.99], [0.01, 0.99], [0.99, 0.01], [0.99, 0.01]])
    right = np.array([[0.9, 0.1], [0.9, 0.1], [0.1, 0.9], [0.1, 0.9]])
    weight, _ = best_weight(backwards, right, actual)
    assert weight == 0.0


def test_a_tie_is_broken_toward_the_smaller_weight():
    # Identical inputs: every weight scores the same. Reporting anything but
    # zero would credit the model with something it did not contribute.
    actual = np.array([0, 1, 0, 1])
    same = np.array([[0.6, 0.4], [0.4, 0.6], [0.6, 0.4], [0.4, 0.6]])
    weight, _ = best_weight(same, same.copy(), actual)
    assert weight == 0.0


def test_the_blend_can_never_score_worse_than_the_market_alone():
    # w = 0 is in the grid, so the market is always available as a fallback.
    actual = np.array([0, 1, 0, 1])
    noise = np.array([[0.9, 0.1], [0.9, 0.1], [0.9, 0.1], [0.9, 0.1]])
    market = np.array([[0.5, 0.5]] * 4)
    _weight, blended = best_weight(noise, market, actual)
    assert blended <= log_loss(market, actual) + 1e-12


# --------------------------------------------------------------------------
# End to end
# --------------------------------------------------------------------------


def test_a_model_with_nothing_the_market_lacks_barely_moves_the_score():
    """The market prices the true probability exactly; the model has only noise.

    Asserting `best_weight == 0` here would be asserting more than the method
    can deliver, and the reason is the module's own subject: the weight is
    fitted on the rows it is scored on, so on a small sample pure noise can pick
    up a non-zero weight by chance. What must stay true is that the GAIN is
    negligible — the model can be handed a weight and still contribute nothing.
    """
    noise = measure(rows(1200), league_key="epl", folds=2)
    informed = measure(rows(1200, model_sees_truth=True), league_key="epl", folds=2)
    assert noise is not None and informed is not None
    assert noise.gain < 0.01
    # And well below a model that genuinely knows something, so this is a
    # statement about the noise rather than about a threshold picked to pass.
    assert informed.gain > 3 * noise.gain
    assert informed.best_weight > noise.best_weight


def test_a_model_that_genuinely_knows_more_earns_some():
    # Guards the test above from passing for the wrong reason: if the harness
    # reported zero regardless, this would fail too.
    result = measure(rows(600, model_sees_truth=True), league_key="epl", folds=2)
    assert result is not None
    assert result.model_earns_weight
    assert result.gain > 0


def test_an_unpriced_market_is_not_measurable_rather_than_a_weight_of_zero():
    # Nothing to blend against. Zero would read as "we checked, the model adds
    # nothing" - a conclusion this data cannot support.
    assert measure(rows(600, priced=False), league_key="epl", folds=2) is None


def test_rows_the_market_did_not_price_are_dropped_from_every_side():
    sample = rows(600)
    for row in sample[:300]:
        for name in ("home", "draw", "away"):
            row.features[f"market_prob_{name}"] = None

    model_p, market_p, actual = collect(sample, folds=2)
    assert len(model_p) == len(market_p) == len(actual)
    assert len(actual) > 0
    assert not np.isnan(market_p).any()


def test_the_market_probabilities_are_devigged_before_comparison():
    _model_p, market_p, _actual = collect(rows(600), folds=2)
    assert np.allclose(market_p.sum(axis=1), 1.0)


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def result(weight, gain=0.0, league="epl"):
    return BlendResult(
        league_key=league,
        market_key="h2h",
        rows=1000,
        model_log_loss=1.0,
        market_log_loss=0.99,
        best_weight=weight,
        blended_log_loss=0.99 - gain,
    )


def test_the_summary_counts_the_zeroes_and_names_the_best():
    text = render_summary(
        [result(0.0), result(0.0), result(0.45, gain=0.0013, league="serie_a")]
    )
    assert "2 of 3 combinations give the model ZERO weight" in text
    assert "serie_a" in text
    assert "w=0.45" in text


def test_the_summary_admits_the_weight_was_fitted_on_the_test_rows():
    # Without this the table reads as an out-of-sample result, which it is not.
    text = render_summary([result(0.0)])
    assert "upper bound" in text
    assert "chosen ON the" in text
    assert "because N were searched" in text


def test_nothing_measured_says_so():
    assert "nothing measured" in render_summary([])


def test_the_two_log_losses_in_this_codebase_agree_where_both_apply():
    """`backtest` and `champion` grade models with different implementations.

    `backtest._log_loss` wraps sklearn; `blend.log_loss` is hand-rolled, and
    `champion`'s paired bootstrap uses that one. So the number that says a
    market is 0.6841 and the number that refuses a challenger at 0.6783 come
    from two functions, and CLAUDE.md prints them in the same tables.

    They agree exactly on normalised rows, which is every input either one
    actually receives - both are fed `predict_proba` output. Pinned rather than
    assumed, because "a dashboard computing ROI its own way would eventually
    disagree with the gate that promotes on it" is this project's own objection
    to exactly this shape, and there is no reason it stops at ROI.

    `blend`'s version is NOT redundant: it renormalises, because a blend of two
    normalised rows stays normalised and a CLIPPED one does not, and an
    unnormalised "probability" scores better than it should by being larger.
    That is the case it exists for and the case sklearn's would not handle.
    """
    import numpy as np

    from better_bettor.backtest import _log_loss

    rng = np.random.default_rng(0)
    for classes in (2, 3):
        raw = rng.random((500, classes)) + 0.05
        probabilities = raw / raw.sum(axis=1, keepdims=True)
        actual = rng.integers(0, classes, 500)

        assert _log_loss(
            actual, probabilities, list(range(classes))
        ) == pytest.approx(log_loss(probabilities, actual), abs=1e-12)

    # The case blend exists for: a row that does not sum to one is normalised
    # rather than rewarded for being large. Three equal values -> -ln(1/3).
    unnormalised = np.array([[0.9, 0.9, 0.9]])
    assert log_loss(unnormalised, np.array([0])) == pytest.approx(np.log(3.0))
