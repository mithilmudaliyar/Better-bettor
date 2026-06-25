"""Section 16 explainability.

The load-bearing test is `test_contributions_sum_to_the_models_own_logit`. The
claim this module makes is that its contributions are EXACT for a scaled linear
model rather than an approximation of SHAP, and the only way to check a claim
like that is against the model's own arithmetic: contributions plus intercept
must reproduce `decision_function` to floating-point tolerance. A test that
merely asserted the top feature "looks reasonable" would pass just as happily
against maths that was subtly wrong.
"""

from __future__ import annotations

import numpy as np
import pytest
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from better_bettor import explain
from better_bettor.backtest import _fit
from better_bettor.explain import contributions

NAMES = ["elo_diff", "form_points_home", "rest_days_away", "consensus_prob_home"]


def _pipeline(*, classes: int, seed: int = 0):
    """A pipeline of the same shape as `backtest._fit`, on synthetic data."""
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(200, len(NAMES)))
    # A real dependence on the first column, so the coefficients are not noise.
    logit = 2.0 * x[:, 0] + 0.5 * x[:, 1]
    y = (logit > 0).astype(int) if classes == 2 else np.digitize(logit, [-1.0, 1.0])
    return make_pipeline(
        SimpleImputer(strategy="median", add_indicator=True),
        StandardScaler(),
        LogisticRegression(max_iter=2000, C=1.0, random_state=seed),
    ).fit(x, y)


def _row(**overrides) -> dict[str, float | None]:
    return {n: 0.5 for n in NAMES} | overrides


# --------------------------------------------------------------------------
# Exactness
# --------------------------------------------------------------------------


@pytest.mark.parametrize("classes", [2, 3])
def test_contributions_sum_to_the_models_own_logit(classes: int):
    pipeline = _pipeline(classes=classes)
    row = _row(elo_diff=1.7, form_points_home=-0.4)
    x = np.array([[row[n] for n in NAMES]])
    model = pipeline.named_steps["logisticregression"]
    scaled = pipeline.named_steps["standardscaler"].transform(
        pipeline.named_steps["simpleimputer"].transform(x)
    )

    for class_index in range(classes):
        contribs = explain.contributions(pipeline, row, NAMES, class_index=class_index)
        total = sum(c.contribution for c in contribs)
        decision = model.decision_function(scaled)[0]

        if classes == 2:
            sign = 1 if class_index == 1 else -1
            logit = float(decision) * sign
            intercept = float(model.intercept_[0]) * sign
        else:
            logit = float(decision[class_index])
            intercept = float(model.intercept_[class_index])

        assert total + intercept == pytest.approx(logit, abs=1e-9)


def test_a_feature_at_the_training_mean_contributes_nothing():
    # The SHAP baseline for a linear model. A feature sitting exactly at the
    # scaler's mean has a standardized value of zero, so it cannot push.
    pipeline = _pipeline(classes=3)
    scaler = pipeline.named_steps["standardscaler"]
    means = dict(zip(NAMES, scaler.mean_[: len(NAMES)], strict=False))
    contribs = explain.contributions(pipeline, means, NAMES, class_index=0)
    named = [c for c in contribs if not c.feature.startswith("missingindicator_")]
    assert all(abs(c.contribution) < 1e-9 for c in named)


def test_a_non_linear_pipeline_raises_rather_than_approximating():
    from sklearn.ensemble import RandomForestClassifier

    rng = np.random.default_rng(0)
    x = rng.normal(size=(60, len(NAMES)))
    forest = make_pipeline(RandomForestClassifier(n_estimators=5, random_state=0)).fit(
        x, (x[:, 0] > 0).astype(int)
    )
    with pytest.raises(TypeError, match="exact only for a scaled linear model"):
        explain.contributions(forest, _row(), NAMES, class_index=1)


# --------------------------------------------------------------------------
# Imputation stays visible
# --------------------------------------------------------------------------


def test_a_missing_feature_is_reported_as_imputed():
    pipeline = _pipeline(classes=3)
    contribs = explain.contributions(
        pipeline, _row(form_points_home=None), NAMES, class_index=0
    )
    form = next(c for c in contribs if c.feature == "form_points_home")
    assert form.imputed is True
    assert "(imputed)" in form.phrase()


def test_a_present_feature_is_not_labelled_imputed():
    pipeline = _pipeline(classes=3)
    contribs = explain.contributions(pipeline, _row(), NAMES, class_index=0)
    form = next(c for c in contribs if c.feature == "form_points_home")
    assert form.imputed is False
    assert "(imputed)" not in form.phrase()


# --------------------------------------------------------------------------
# The sentence
# --------------------------------------------------------------------------


def _c(
    feature: str, contribution: float, value: float | None = None
) -> explain.Contribution:
    """A contribution, defaulting to the POSITIVE-coefficient case.

    With no `value` the feature is assumed to have moved the same way it
    pushed, which is what a positive coefficient does and what most of these
    columns have. Pass `value` explicitly to build the negative-coefficient
    case, where the two signs come apart - see the test below.
    """
    if value is None:
        value = 1.0 if contribution >= 0 else -1.0
    return explain.Contribution(feature, value, contribution)


def test_the_sentence_names_the_drivers_and_the_counterweight():
    sentence = explain.reason_for(
        "Home", 0.62, [_c("elo_diff", 0.9), _c("rest_days_home", -0.5)]
    )
    assert "62.0%" in sentence
    assert "mainly because of a clear Elo rating advantage to the home side" in sentence
    assert "despite a congested fixture list for the home side" in sentence


def test_direction_flips_the_phrase_rather_than_negating_it():
    up = explain.reason_for("Home", 0.5, [_c("rest_days_home", 0.9)])
    down = explain.reason_for("Home", 0.5, [_c("rest_days_home", -0.9)])
    assert "well-rested home side" in up
    assert "congested fixture list" in down
    # Not "a negative amount of rest", which is what one template per column
    # would have produced.
    assert "not " not in down


def test_negligible_contributions_are_not_listed_as_reasons():
    sentence = explain.reason_for(
        "Home", 0.5, [_c("elo_diff", 1.0), _c("form_points_home", 0.001)]
    )
    assert "recent run" not in sentence


def test_cancelling_inputs_are_reported_as_cancelling():
    assert "no single feature driving it" in explain.reason_for("Home", 0.34, [])


def test_no_probability_points_are_claimed_for_a_logit():
    # The contribution is +0.9 logits; the sentence must not turn that into a
    # percentage, because the conversion is not linear.
    sentence = explain.reason_for("Home", 0.62, [_c("elo_diff", 0.9)])
    assert "0.9" not in sentence
    assert sentence.count("%") == 1


def test_an_untemplated_column_reads_as_a_gap_not_as_prose():
    sentence = explain.reason_for("Home", 0.5, [_c("some_new_column", 1.0)])
    assert "a higher some_new_column" in sentence


def test_every_feature_the_model_receives_has_a_template():
    # The guard against a rename producing a plausible sentence about the wrong
    # thing. These are the 17 columns the model actually gets (Phase 3's finding).
    from better_bettor.backtest import NON_TRANSFERABLE_PREFIXES

    expected = {
        "elo_home",
        "elo_away",
        "elo_diff",
        "elo_expectation_home",
        "form_points_home",
        "form_points_away",
        "form_goals_scored_home",
        "form_goals_scored_away",
        "form_goals_conceded_home",
        "form_goals_conceded_away",
        "rest_days_home",
        "rest_days_away",
        "matches_played_home",
        "matches_played_away",
        "consensus_prob_home",
        "consensus_prob_draw",
        "consensus_prob_away",
    }
    missing = expected - set(explain.TEMPLATES)
    assert not missing, f"no plain-English template for {sorted(missing)}"
    # And nothing the model never sees, so the table cannot rot into a list of
    # phrases for dropped columns.
    assert not any(t.startswith(NON_TRANSFERABLE_PREFIXES) for t in explain.TEMPLATES)


# --------------------------------------------------------------------------
# News-driven shifts
# --------------------------------------------------------------------------


def test_a_news_driven_shift_says_so():
    line = explain.describe_shift("Home", 0.40, 0.52, news="Player X ruled out")
    assert "moved up" in line
    assert "after confirmed news: Player X ruled out" in line


def test_an_unattributed_shift_does_not_imply_news():
    line = explain.describe_shift("Home", 0.52, 0.40)
    assert "moved down" in line
    assert "no validated news update" in line


def test_an_unchanged_number_is_not_reported_as_a_move():
    assert "unchanged" in explain.describe_shift("Home", 0.500, 0.502)


# --------------------------------------------------------------------------
# Glossary
# --------------------------------------------------------------------------


def test_the_glossary_is_case_and_space_insensitive():
    assert explain.define("  CLV ") == explain.define("clv")


def test_an_undocumented_term_returns_none_rather_than_a_definition():
    assert explain.define("asian handicap") is None


def test_the_vig_entry_states_the_structural_edge_plainly():
    assert "before any bettor's skill or luck" in explain.define("vig")


def test_every_glossary_key_is_lowercase():
    # `define` lowercases its input, so an uppercase key would be unreachable.
    assert all(k == k.lower() for k in explain.GLOSSARY)


def test_the_phrase_describes_the_feature_and_the_clause_describes_its_push():
    """Two different questions, and they were sharing one sign.

    The templates describe the FEATURE - "a strong home-side rating" is a claim
    about the rating - while "mainly because of" against "despite" describes
    its push on the outcome. Selecting the phrase by the sign of the
    contribution inverts every column whose coefficient is negative.

    Live proof: a Barcelona home fixture priced at 1.28 was explained as
    "mainly because of the cross-book consensus leaning to the home side, the
    cross-book consensus leaning to the away side and the cross-book consensus
    leaning to a draw". Three probabilities that sum to one cannot all be
    rising, and the market was emphatically not leaning to a draw. The truth is
    that it leaned AWAY from the draw, and that is why Home was high.
    """
    # Feature BELOW its mean, pushing the outcome UP: a negative coefficient.
    sentence = explain.reason_for(
        "Home", 0.82, [_c("consensus_prob_draw", 0.9, value=-1.4)]
    )
    assert "mainly because of" in sentence, "a positive contribution still supports"
    assert "leaning away from a draw" in sentence
    assert "leaning to a draw" not in sentence

    # And the mirror: feature ABOVE its mean, pushing the outcome DOWN.
    mirror = explain.reason_for(
        "Home", 0.10, [_c("consensus_prob_draw", -0.9, value=1.4)]
    )
    assert "held back by" in mirror
    assert "leaning to a draw" in mirror


def test_the_one_non_linear_model_this_codebase_builds_is_refused_not_crashed():
    """The refusal was written and was unreachable for the real case.

    `contributions` documents raising rather than approximating - and its
    detection read `pipeline.steps` one statement before the check. The only
    non-linear model this codebase builds is `_fit(calibrate=True)`, a
    CalibratedClassifierCV, which has no `.steps` at all: it raised
    AttributeError, which `predict._explanations` does not catch (by design -
    it catches TypeError and ValueError so an absent explanation never stops a
    prediction being logged) and which therefore left `predict.run` entirely.

    `calibrate` is a first-class ModelSpec field, so one promoted calibrated
    champion plus `--explain` ends the tick.

    Built from the real `_fit` and not a stub, because a stub is what let this
    survive: any object without `.steps` reproduces the crash, and only the
    genuine one proves the path a promotion would take.
    """
    rng = np.random.default_rng(0)
    x = rng.normal(size=(200, 3))
    y = (rng.random(200) < 0.5).astype(int)
    calibrated = _fit(x, y, seed=0, calibrate=True)

    with pytest.raises(TypeError, match="not a pipeline at all"):
        contributions(calibrated, {"a": 1.0}, ["a", "b", "c"], class_index=0)


def _rest_pipeline(*, home_coef, away_coef):
    """A fitted linear pipeline whose only two columns are the rest pair."""
    rng = np.random.default_rng(0)
    x = rng.normal(size=(200, 2))
    y = (x @ np.array([home_coef, away_coef]) + rng.normal(scale=0.1, size=200) > 0)
    return _fit(x, y.astype(int), seed=0)


def test_one_number_written_twice_is_named_once():
    """Both teams play the same matchday, so the two rest figures are equal.

    Measured on the live bundesliga board 2026-08-28: identical on 6 of 10
    fixtures, correlated +0.9960 over 6,261 training rows - tighter than the
    elo pair this module already documents at 0.9934. A linear model splits one
    weight across the two columns with opposite signs, so Section 16 named both
    in opposite clauses as competing football facts, while the pair carried
    39-62% of the gross push and 78-100% of it cancelled.

    `MIN_SHARE` exists to stop a negligible contribution being named; the pair
    defeated it by splitting one negligible NET into two large halves.
    """
    model = _rest_pipeline(home_coef=-1.0, away_coef=1.0)
    names = ["rest_days_home", "rest_days_away"]

    out = contributions(model, {n: 105.0 for n in names}, names, class_index=1)

    assert [c.feature for c in out] == ["rest_days_both"]
    assert "gap since either side last played" in out[0].phrase() or (
        "congested fixture list for both sides" in out[0].phrase()
    )


def test_collapsing_the_pair_preserves_the_exact_shap_sum():
    """The identity this module is tested on is term-for-term, and summing two
    exact contributions is exact. If the collapse were an approximation it
    would be the quiet kind - a number that still adds up to something."""
    model = _rest_pipeline(home_coef=-1.0, away_coef=0.4)
    names = ["rest_days_home", "rest_days_away"]
    features = {n: 105.0 for n in names}

    collapsed = sum(
        c.contribution for c in contributions(model, features, names, class_index=1)
    )
    raw = model.steps[-1][1]
    scaled = model.steps[1][1].transform(
        model.steps[0][1].transform(np.array([[105.0, 105.0]]))
    )[0]
    expected = float(raw.coef_[0] @ scaled)

    assert collapsed == pytest.approx(expected, abs=1e-12)


def test_two_different_rest_figures_stay_two_reasons():
    """A midweek game makes them genuinely differ, and the DIFFERENCE is the
    only part of this pair that was ever information."""
    model = _rest_pipeline(home_coef=-1.0, away_coef=1.0)
    names = ["rest_days_home", "rest_days_away"]

    out = contributions(
        model, {"rest_days_home": 3.0, "rest_days_away": 105.0}, names, class_index=1
    )

    assert {c.feature for c in out} == set(names)


def test_two_absences_are_not_one_value_written_twice():
    """`_fit` adds a missingness indicator precisely so "no rest history" stays
    distinct from "rest sits at the median", and collapsing two imputed columns
    would put the median back where the absence was."""
    model = _rest_pipeline(home_coef=-1.0, away_coef=1.0)
    names = ["rest_days_home", "rest_days_away"]

    out = contributions(
        model, {"rest_days_home": None, "rest_days_away": None}, names, class_index=1
    )

    assert "rest_days_both" not in {c.feature for c in out}
