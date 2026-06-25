"""Why the model said that, in plain language (Section 16).

Section 16 has one hard requirement and one easy trap.

The requirement: **zero runtime dependency on any LLM.** The sentences here come
from rule-based templates keyed to feature names. An LLM-written version is a
clearly optional upgrade later, never something the core system needs to be
reachable to produce a pick's reasoning.

The trap is that "SHAP values" sounds like it needs the `shap` package. It does
not, because the model is a logistic regression behind a standard scaler
(`backtest._fit`). For a linear model the SHAP value of feature j against a
mean baseline is exactly

    coef[class, j] * (x_j - mean_j) / scale_j

- the standardized value times its coefficient. That is not an approximation of
SHAP, it *is* SHAP for this model class, computed in one multiply. Adding a
sampling-based explainer would be slower, dependent, and less accurate at once.

So the contributions are exact, and they are in **logit** units. That matters
for how they are phrased: a contribution of +0.4 does not mean "40% more likely",
and the templates never say so. They rank and describe direction, and the
probability stays the number the model actually reported.

**A feature that was imputed is stated as imputed.** `_fit` adds a missingness
indicator precisely so "no form history" stays distinguishable from "form sits
at the median", and an explanation that presented an imputed median as a
measured value would undo that at the exact point a human reads it (Section 2).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# --------------------------------------------------------------------------
# Feature -> phrase templates
# --------------------------------------------------------------------------

# One entry per feature the model can receive, as (rising phrase, falling
# phrase). The pair is needed because the same column reads differently in each
# direction: a *low* rest-days figure is a fixture-congestion story, not a
# negative amount of rest.
#
# Deliberately keyed on exact names rather than prefixes where the sides differ,
# so a renamed column produces a missing template (caught by a test) instead of
# a plausible sentence about the wrong thing.
TEMPLATES: dict[str, tuple[str, str]] = {
    "elo_diff": (
        "a clear Elo rating advantage to the home side",
        "an Elo rating edge to the away side",
    ),
    "elo_home": ("a strong home-side rating", "a weak home-side rating"),
    "elo_away": ("a strong away-side rating", "a weak away-side rating"),
    # Named as the win chance the ratings IMPLY, not as "ratings that favour
    # the home side" - which is what `elo_diff` above already says, in words a
    # reader cannot tell apart from these. The two columns are the same
    # quantity twice (`elo_expectation_home` is a fixed monotone transform of
    # `elo_diff`, corr 0.993 over 6,288 bundesliga rows), so a linear model
    # splits the weight between them with opposite signs - measured at -0.0981
    # and +0.1135 - and they land in opposite clauses of one sentence:
    #
    #   "mainly because of a clear Elo rating advantage to the home side,
    #    despite ... ratings that favour the home side outright"
    #
    # On that fixture the pair carried 18.6% of the gross push and 92.3% of it
    # cancelled, while ranking second and third - so two of the three reasons
    # named were two halves of one term worth nothing. Distinct wording does
    # not fix the collinearity; it stops the sentence denying itself, and
    # leaves what the model is doing visible instead of disguised.
    "elo_expectation_home": (
        "a high ratings-implied win chance for the home side",
        "a low ratings-implied win chance for the home side",
    ),
    "form_points_home": (
        "a good recent run for the home side",
        "a poor recent run for the home side",
    ),
    "form_points_away": (
        "a good recent run for the away side",
        "a poor recent run for the away side",
    ),
    "form_goals_scored_home": (
        "the home side scoring freely lately",
        "the home side struggling to score lately",
    ),
    "form_goals_scored_away": (
        "the away side scoring freely lately",
        "the away side struggling to score lately",
    ),
    "form_goals_conceded_home": (
        "the home side leaking goals lately",
        "the home side keeping things tight lately",
    ),
    "form_goals_conceded_away": (
        "the away side leaking goals lately",
        "the away side keeping things tight lately",
    ),
    "rest_days_home": (
        "a well-rested home side",
        "a congested fixture list for the home side",
    ),
    "rest_days_away": (
        "a well-rested away side",
        "a congested fixture list for the away side",
    ),
    # Both sides, when the two figures are the same number - see `_LEVEL_PAIRS`
    # and `_collapse_level_pairs`. Phrased as the calendar fact it is rather
    # than as a comparison between the teams, which is what "a well-rested away
    # side" reads as and is not what it means.
    "rest_days_both": (
        "a long gap since either side last played",
        "a congested fixture list for both sides",
    ),
    "matches_played_home": (
        "a long season already played by the home side",
        "an early-season home side with little history to go on",
    ),
    "matches_played_away": (
        "a long season already played by the away side",
        "an early-season away side with little history to go on",
    ),
    "consensus_prob_home": (
        "the cross-book consensus leaning to the home side",
        "the cross-book consensus leaning away from the home side",
    ),
    "consensus_prob_draw": (
        "the cross-book consensus leaning to a draw",
        "the cross-book consensus leaning away from a draw",
    ),
    "consensus_prob_away": (
        "the cross-book consensus leaning to the away side",
        "the cross-book consensus leaning away from the away side",
    ),
    "consensus_prob_over": (
        "the cross-book consensus leaning to the over",
        "the cross-book consensus leaning to the under",
    ),
    "consensus_prob_under": (
        "the cross-book consensus leaning to the under",
        "the cross-book consensus leaning to the over",
    ),
}

# An imputer's indicator columns arrive as `missingindicator_<name>`.
_MISSING_PREFIX = "missingindicator_"


@dataclass(frozen=True)
class Contribution:
    """One feature's exact push on one class's logit."""

    feature: str
    value: float
    contribution: float
    imputed: bool = False

    @property
    def direction(self) -> int:
        """Whether this feature pushes the outcome UP or down.

        The sign of the contribution, which is what decides "mainly because of"
        against "despite". Not the same question as which way the feature
        itself moved - see `value_direction`.
        """
        return 1 if self.contribution >= 0 else -1

    @property
    def value_direction(self) -> int:
        """Whether the feature itself sits ABOVE or below its training mean.

        The templates describe the feature, not its effect: "a strong home-side
        rating" is a claim about the rating. Selecting between the pair by the
        sign of the CONTRIBUTION inverts every column whose coefficient is
        negative, and it did - a Barcelona home fixture priced at 1.28 was
        explained as "mainly because of the cross-book consensus leaning to the
        home side, the cross-book consensus leaning to the away side and the
        cross-book consensus leaning to a draw". All three read as rising, the
        three probabilities sum to one, and the market was emphatically not
        leaning to a draw. What was true is that the consensus leaned AWAY from
        the draw and the away side, and that is why Home was high.

        `value` is the standardized feature, so its sign is the deviation from
        the mean directly. Zero deviation contributes nothing and is filtered
        out before any phrase is asked for.
        """
        return 1 if self.value >= 0 else -1

    def phrase(self) -> str:
        """This contribution as a clause, or a plain fallback if untemplated.

        The fallback names the feature and its direction rather than inventing
        prose for it. A column with no template is a gap in this module, and it
        should read as one.
        """
        if self.feature.startswith(_MISSING_PREFIX):
            return f"missing data for {self.feature.removeprefix(_MISSING_PREFIX)}"
        rising, falling = TEMPLATES.get(
            self.feature, (f"a higher {self.feature}", f"a lower {self.feature}")
        )
        clause = rising if self.value_direction > 0 else falling
        return f"{clause} (imputed)" if self.imputed else clause


# Pairs that carry ONE number twice, and the reason they do.
#
# Both teams in a fixture played on the same matchday, so `rest_days_home` and
# `rest_days_away` are usually the identical value - measured on the live
# bundesliga board 2026-08-28, identical on 6 of 10 fixtures, and correlated at
# **+0.9960** over 6,261 training rows, which is tighter than the elo pair this
# module already documents at 0.9934.
#
# A linear model then splits one weight across two columns with opposite signs
# (-0.0669 / +0.0845 on Home, +0.1201 / -0.1179 on Away), and Section 16 named
# both, in opposite clauses, as if they were two competing football facts:
#
#   "mainly because of a well-rested away side ... despite a well-rested
#    home side"
#
# On that board the pair was **39-62% of the whole gross push** and ranked
# first and second on every class, while **78-100% of it cancelled** - 100% on
# Away, net -0.0004 of 1.579. So over half of the stated explanation was one
# calendar fact counted twice and worth nothing.
#
# `MIN_SHARE` already exists to stop a negligible contribution being named. The
# pair defeated it by splitting one negligible NET into two large halves, so
# the fix is to let that guard see the right quantity rather than to add a new
# one. Summing is exact - the SHAP identity that `contributions` is tested
# against holds term for term - and this changes no probability, only which
# reasons get named, which is Section 16's own remit rather than Section 10's.
#
# `rest_days` only, and measured rather than assumed general: on the same board
# `elo`, `form_points`, `form_goals_conceded`, `matches_played` and
# `consensus_prob` were identical on 0 of 10 fixtures, and `form_goals_scored`
# on 1 - a genuine coincidence between two teams rather than one number written
# twice. Same standing rule as `canonical.MARKET_ALIASES`: only what has been
# seen in real data is listed.
_LEVEL_PAIRS = {"rest_days": "rest_days_both"}


def _collapse_level_pairs(out: list[Contribution], features) -> list[Contribution]:
    """Merge a `X_home`/`X_away` pair that is one value written twice.

    Compared on the RAW feature values, never on `Contribution.value`: that is
    the STANDARDIZED figure, and the two columns have their own means and
    scales (sd 14.29 against 14.03 on bundesliga rest days), so one number
    written twice standardizes to two different numbers and the first version
    of this check never fired.

    Both sides must be present. Two imputed values are not one value written
    twice - they are two absences, and `_fit`'s missingness indicators say so
    separately, which is exactly the distinction the imputed labelling exists
    to keep.
    """
    by_name = {c.feature: c for c in out}
    merged = []
    dropped: set[str] = set()
    for base, name in _LEVEL_PAIRS.items():
        home, away = by_name.get(f"{base}_home"), by_name.get(f"{base}_away")
        raw_home, raw_away = features.get(f"{base}_home"), features.get(f"{base}_away")
        if home is None or away is None:
            continue
        if raw_home is None or raw_away is None or raw_home != raw_away:
            continue
        dropped |= {home.feature, away.feature}
        merged.append(
            Contribution(
                feature=name,
                value=home.value,
                contribution=home.contribution + away.contribution,
                imputed=home.imputed or away.imputed,
            )
        )
    if not merged:
        return out
    return [c for c in out if c.feature not in dropped] + merged


def contributions(
    pipeline,
    features: dict[str, float | None],
    feature_names: list[str] | tuple[str, ...],
    *,
    class_index: int,
) -> list[Contribution]:
    """Exact per-feature contributions to one class's logit, largest first.

    `pipeline` is the fitted `backtest._fit` pipeline: imputer, scaler, logistic
    regression. Reaching into it by step index would break the first time a step
    is inserted, so the steps are found by type.

    Raises rather than degrading if the pipeline is not the linear one this maths
    is exact for. An explanation that is quietly approximate is worse than no
    explanation, because it reads identically.
    """
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    # `.steps` FIRST, and as a check rather than an access. The refusal below
    # is the documented behaviour - raise rather than approximate - and it was
    # unreachable for the one non-linear model this codebase actually builds:
    # `_fit(calibrate=True)` returns a CalibratedClassifierCV, which has no
    # `.steps` at all, so the line meant to detect a wrong pipeline raised
    # AttributeError one statement before it. `predict._explanations` catches
    # (TypeError, ValueError) - by design, so an absent explanation never stops
    # a prediction being logged - and AttributeError went straight past it and
    # out of `predict.run`, ending the tick.
    #
    # Not a hypothetical: `calibrate` is a first-class ModelSpec field and the
    # isotonic variant is one CLAUDE.md records having been measured. One
    # promoted calibrated champion and `predict --explain` stops the loop.
    if not hasattr(pipeline, "steps"):
        raise TypeError(
            "contributions() is exact only for a scaled linear model; this is "
            f"a {type(pipeline).__name__}, which is not a pipeline at all"
        )
    steps = {type(step): step for _, step in pipeline.steps}
    model = steps.get(LogisticRegression)
    scaler = steps.get(StandardScaler)
    imputer = steps.get(SimpleImputer)
    if model is None or scaler is None:
        raise TypeError(
            "contributions() is exact only for a scaled linear model; this "
            f"pipeline is {[type(s).__name__ for _, s in pipeline.steps]}"
        )

    raw = np.array(
        [
            [
                float("nan") if features.get(n) is None else float(features[n])
                for n in feature_names
            ]
        ]
    )
    imputed_mask = np.isnan(raw[0])
    filled = imputer.transform(raw) if imputer is not None else raw
    standardized = scaler.transform(filled)[0]

    # Multiclass coef_ is (n_classes, n_features); binary is (1, n_features) and
    # class 1 is the positive class, so class 0's pushes are the negation.
    coef = model.coef_
    row = coef[class_index] if coef.shape[0] > 1 else coef[0]
    if coef.shape[0] == 1 and class_index == 0:
        row = -row

    # The imputer appends its indicator columns after the originals, so the
    # supplied names line up only for the first len(feature_names) entries.
    names = list(feature_names)
    indicated = [f"{_MISSING_PREFIX}{n}" for n in np.array(feature_names)[imputed_mask]]
    names += indicated[: len(row) - len(names)]
    names += [f"{_MISSING_PREFIX}col{i}" for i in range(len(row) - len(names))]

    out = [
        Contribution(
            feature=name,
            value=float(standardized[i]),
            contribution=float(row[i] * standardized[i]),
            imputed=bool(i < len(imputed_mask) and imputed_mask[i]),
        )
        for i, name in enumerate(names)
    ]
    return sorted(
        _collapse_level_pairs(out, features), key=lambda c: -abs(c.contribution)
    )


# --------------------------------------------------------------------------
# The sentence
# --------------------------------------------------------------------------

DEFAULT_TOP_N = 3

# Below this share of the total absolute push, a feature is not worth naming -
# listing six near-zero contributions reads as six reasons when there is really
# one. A share rather than an absolute logit value, so it travels across markets
# whose coefficients are on different scales.
MIN_SHARE = 0.05


def reason_for(
    outcome: str,
    probability: float,
    top: list[Contribution],
    *,
    top_n: int = DEFAULT_TOP_N,
    min_share: float = MIN_SHARE,
) -> str:
    """One plain-language sentence, from templates only.

    Says "mainly because of" and then the drivers, in the model's own order. It
    does not translate logit contributions into probability points, because that
    conversion is not linear and a stated "+4%" would be wrong in a way a reader
    could not detect.
    """
    total = sum(abs(c.contribution) for c in top) or 1.0
    named = [c for c in top[:top_n] if abs(c.contribution) / total >= min_share]
    if not named:
        return (
            f"Model puts {outcome} at {probability:.1%}, with no single feature "
            "driving it - the inputs roughly cancel out."
        )

    supporting = [c.phrase() for c in named if c.direction > 0]
    against = [c.phrase() for c in named if c.direction < 0]

    parts = [f"Model puts {outcome} at {probability:.1%}"]
    if supporting:
        parts.append("mainly because of " + _join(supporting))
    if against:
        parts.append(("despite " if supporting else "held back by ") + _join(against))
    return ", ".join(parts) + "."


def _join(clauses: list[str]) -> str:
    if len(clauses) == 1:
        return clauses[0]
    return ", ".join(clauses[:-1]) + " and " + clauses[-1]


# --------------------------------------------------------------------------
# A pick that moved because of news (Section 16)
# --------------------------------------------------------------------------


# Below this, a move is rounding rather than news. Exported so a caller can ask
# "did this move at all" without re-deciding the threshold and drifting from it.
SHIFT_FLOOR = 0.005


def moved(before: float | None, after: float) -> bool:
    """Whether `describe_shift` would report a move rather than "unchanged"."""
    return before is not None and abs(after - before) >= SHIFT_FLOOR


def describe_shift(
    outcome: str, before: float, after: float, *, news: str | None = None
) -> str:
    """Why this number is not the number shown last time.

    Section 16 requires a news-driven change to be stated rather than silently
    displayed as a different figure. Without `news` this still reports the move
    and says the cause is unattributed - which is the honest version, and the
    one that stops a reader inferring an injury that was never reported.
    """
    delta = after - before
    if abs(delta) < SHIFT_FLOOR:
        return f"{outcome} unchanged at {after:.1%}."
    moved = "up" if delta > 0 else "down"
    if news:
        return (
            f"{outcome} moved {moved} from {before:.1%} to {after:.1%} after "
            f"confirmed news: {news}."
        )
    return (
        f"{outcome} moved {moved} from {before:.1%} to {after:.1%}; no validated "
        "news update is attached to this change, so the cause is the price and "
        "feature refresh rather than team news."
    )


# --------------------------------------------------------------------------
# Glossary (Section 16's inline tooltips)
# --------------------------------------------------------------------------

# Definitions, not marketing. The vig entry says plainly that the overround is
# charged before any skill or luck enters, because Section 17 requires the house
# edge presented honestly rather than softened.
GLOSSARY: dict[str, str] = {
    "decimal odds": (
        "The total return per unit staked, stake included. 3.00 returns 3.00 on "
        "a 1.00 stake - 2.00 of profit. Every price in this system is stored in "
        "decimal form, converted at ingestion, so nothing downstream has to "
        "guess which convention a provider used."
    ),
    "implied probability": (
        "1 / decimal odds. A price of 4.00 implies 25%. This is what the book's "
        "price says about the outcome's chance, before removing the vig."
    ),
    "vig": (
        "Also juice or overround. Book prices imply probabilities that sum to "
        "MORE than 100%; the excess is the bookmaker's structural margin. At "
        "the benchmark book here it runs about 0.8-1.2 probability points per "
        "outcome. It is charged before any bettor's skill or luck enters, and it "
        "is the bar an edge has to clear - not a fee taken from the winnings."
    ),
    "de-vigging": (
        "Removing the overround to get a fair probability that sums to 100%. "
        "The market baseline this system is graded against is de-vigged, "
        "because comparing a model to a price that sums to 105% would flatter "
        "the model by exactly that margin."
    ),
    "clv": (
        "Closing-line value: whether the price moved toward your pick between "
        "when you took it and when the market closed. It is the primary "
        "promotion criterion (Section 19) ahead of ROI, because ROI over a few "
        "thousand bets is mostly variance while the line moving toward a pick "
        "says the model saw something the market had not yet priced. Measured "
        "within ONE book against its own opening price - across books it would "
        "measure the gap between two books instead of movement in one."
    ),
    "kelly stake": (
        "A stake size proportional to the edge and inversely to the odds. Full "
        "Kelly maximises long-run growth only if the probability estimate is "
        "exactly right, which it never is, so this system uses a fraction of it "
        "(a quarter by default) and ramps into that fraction as a market builds "
        "a calibration record - otherwise it would stake hardest when it knew "
        "least."
    ),
    "unit": (
        "One unit is one flat stake. P&L is reported in units so results are "
        "comparable across bankrolls and across time - and so hit rate and "
        "profit stay separable. 10 wins at 3.00 and 10 losses at 1 unit flat is "
        "a 50% hit rate and +10 units."
    ),
    "log loss": (
        "The scoring rule these models are graded on. It punishes confident "
        "wrong answers far more than uncertain ones, which is why it is used "
        "instead of accuracy: a model that says 90% and is wrong should lose "
        "more than one that said 55% and was wrong."
    ),
    "calibration": (
        "Whether stated probabilities match observed frequencies - when the "
        "model says 60%, does it happen about 60% of the time. Distinct from "
        "being right often. A well-calibrated model can be unprofitable, and a "
        "profitable one can be badly calibrated."
    ),
    "closing line": (
        "The last price a book offers before the event starts. It is the "
        "sharpest number the market produces, which is what makes beating it "
        "meaningful and why it is the yardstick for CLV."
    ),
    "void": (
        "A settlement state that is neither a win nor a loss - a postponed or "
        "abandoned match returns the stake. Counted as its own outcome, because "
        "scoring voids as losses would penalise a model for the weather."
    ),
}


def define(term: str) -> str | None:
    """A glossary definition, or None if this system does not have one.

    None rather than a generated definition. A confident-sounding explanation of
    a betting term the system does not actually document is precisely the kind
    of plausible filler Section 16's educational purpose is defeated by.
    """
    return GLOSSARY.get(term.strip().lower())
