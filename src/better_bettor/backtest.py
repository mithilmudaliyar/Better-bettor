"""Walk-forward backtest for the 1X2 market (Sections 9, 19).

Three rules from Section 9 are enforced here rather than left to discipline:

  1. **Walk-forward only.** Train on the past, test strictly on the future. A
     k-fold split on time-series sports data leaks tomorrow's league table into
     yesterday's prediction and produces a beautiful, meaningless score.
  2. **Proper scoring rules.** Log loss and Brier, not accuracy. A model that
     always picks the favourite has high accuracy and loses money; only a
     proper score notices that its probabilities are wrong.
  3. **Calibration is part of the model, not a garnish.** Raw classifier outputs
     are not probabilities, and every downstream number — Kelly stake, expected
     value, the Section 19 gate — is computed as if they were.

And one rule from Section 2: the comparison that matters is against the market,
not against a coin. A model that beats a uniform guess is worthless; the bar is
the de-vigged bookmaker price, because that is what would have to be beaten to
make money. Both baselines are printed so the difference stays visible.

    uv run python -m better_bettor.backtest epl
"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from sklearn.calibration import CalibratedClassifierCV
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import log_loss
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from better_bettor.features import (
    BENCHMARK_BOOK,
    MARKETS,
    MATCH_ODDS,
    FeatureRow,
    build_features,
)
from better_bettor.paper import corrected_z, family_size_for
from better_bettor.registry import load_registry
from better_bettor.storage import db

# Features whose value is only known at kickoff. Excluded by default: including
# them scores a model that saw the closing line while claiming to bet at the
# open. Available deliberately, never accidentally.
KICKOFF_ONLY_PREFIXES = ("closing_prob_", "drift_")

# Features that describe the BOOK POPULATION rather than the match. Excluded
# from the model by default — while remaining available to the market baseline
# the model is scored against — because they do not survive the trip from the
# archive to a live board, and because removing them turns out to help anyway.
#
# The skew is not subtle once it is looked at. The archive's recent seasons are
# priced by two books; the live board carries twenty-two. So `books_priced` is
# 2 in training and 22 in production, `consensus_spread_*` is ~0.002 against
# ~0.008, and `best_price_overround` is +0.054 against -0.001 — taking the best
# of twenty-two books strips the margin entirely. `market_prob_*` is worse
# still: it is Pinnacle's price, and Pinnacle is not one of the twenty-two, so
# it arrives as a median-imputed blank.
#
# Observed live before this exclusion existed: twenty-two books priced Newcastle
# at home at 4.10 and the model, reading a live board through coefficients
# fitted on a two-book one, called it 0.505. The consensus LEVEL was correct in
# the feature row (0.252) — the population terms around it were what broke.
#
# Measured on the full archive, weighted walk-forward log loss:
#
#                      all features   without benchmark   without population
#   EPL h2h                  0.9739              0.9717               0.9690
#   EPL totals               0.6866              0.6866               0.6841
#   Championship h2h         1.0495              1.0479               1.0450
#
# Better on all three, so this costs nothing. The de-vigged consensus LEVEL is
# what transfers between book populations and it stays; how many books there
# were and how much they disagreed does not, and goes. Pass `--without` with no
# arguments to restore everything and re-measure.
NON_TRANSFERABLE_PREFIXES = (
    "market_prob_",             # one named book's price; absent live
    "market_overround_open",    # that book's margin
    "benchmark_vs_consensus_",  # that book against the field
    "books_priced",             # 2 in the archive, 22 live
    "consensus_spread_",        # dispersion scales with the number of books
    "best_price_overround",     # best-of-N margin, and N differs by 10x
)

# Not a feature at all: the price a bet would settle at. Feeding the payout into
# the model that decides whether to bet is circular, so it is excluded from the
# input matrix everywhere and read only when settling simulated bets.
PAYOUT_PREFIX = "best_price_"

# One season of fixtures. The first fold needs enough history to be worth
# training on at all; below this the "model" is fitting a handful of matches.
MIN_TRAIN_ROWS = 380

NEWLINE = chr(10)


@dataclass(frozen=True)
class FoldResult:
    """One walk-forward step: trained on everything before it, tested on it."""

    train_rows: int
    test_rows: int
    priced_rows: int
    first_kickoff: str
    last_kickoff: str
    # Scored on the priced rows only, so it is comparable to the market below.
    # A model scored on every match against a market scored only on the matches
    # it priced is not a comparison — the unpriced ones are systematically the
    # harder fixtures, and the gap flatters whichever side skipped them.
    model_log_loss: float
    model_brier: float
    market_log_loss: float
    market_brier: float
    # The model on every row, priced or not. That is what it would actually be
    # asked to do in production, and it is worse; kept as its own number rather
    # than blended into the headline one.
    model_log_loss_all_rows: float
    calibration_error: float
    uniform_log_loss: float
    # Flat-stake simulation at the best price on offer. Section 19 is graded on
    # unit ROI with a confidence interval excluding zero, not on log loss, and a
    # model can score worse in aggregate while still finding profitable pockets
    # — or score well and find none.
    bets: int
    staked: float
    returned: float
    # Sum of squared per-bet profit, carried so the interval below is computed
    # from the real spread of outcomes rather than from aggregates.
    profit_sq: float


@dataclass(frozen=True)
class BacktestReport:
    league_key: str
    market_key: str
    folds: tuple[FoldResult, ...]
    feature_names: tuple[str, ...]
    used_kickoff_only_features: bool
    excluded_rows: int
    # Folds that produced no comparable numbers because the block carried no
    # market price at all. Asking for five folds and reading two is a different
    # experiment from the one that was requested, so the difference is stated.
    dropped_folds: int = 0
    # Feature name -> how many of the REPORTED folds were trained without a
    # single observed value for it. Empty is the normal case.
    absent_features: tuple[tuple[str, int], ...] = ()

    @property
    def model_log_loss(self) -> float:
        return _weighted(self.folds, "model_log_loss")

    @property
    def model_brier(self) -> float:
        return _weighted(self.folds, "model_brier")

    @property
    def market_brier(self) -> float | None:
        """The baseline the model's Brier has to be read against.

        It was computed per fold from the beginning and never aggregated or
        printed, so the report showed a model Brier with nothing beside it -
        which is uninterpretable in exactly the way this module's rule 2 warns
        about for accuracy. A number is not a proper score on its own; it is a
        proper score compared to something.

        None with no folds, matching `market_log_loss` exactly - two baselines
        that disagreed about when they are measurable would be worse than one
        missing number.
        """
        return _weighted(self.folds, "market_brier") if self.folds else None

    @property
    def model_log_loss_all_rows(self) -> float:
        return _weighted(self.folds, "model_log_loss_all_rows")

    @property
    def calibration_error(self) -> float:
        return _weighted(self.folds, "calibration_error")

    @property
    def bets(self) -> int:
        return sum(f.bets for f in self.folds)

    @property
    def roi(self) -> float | None:
        """Profit per unit staked. None when nothing qualified — no bets is a
        result, not a zero return."""
        staked = sum(f.staked for f in self.folds)
        if staked <= 0:
            return None
        return (sum(f.returned for f in self.folds) - staked) / staked

    @property
    def market_log_loss(self) -> float | None:
        return _weighted(self.folds, "market_log_loss") if self.folds else None

    @property
    def beats_the_market(self) -> bool | None:
        """None means the question could not be asked, which is not the same as
        a no — Section 4's distinction between a failure to measure and a
        measurement of failure."""
        if self.market_log_loss is None:
            return None
        return self.model_log_loss < self.market_log_loss


def walk_forward(
    rows: list[FeatureRow],
    *,
    n_folds: int = 5,
    min_train_rows: int = MIN_TRAIN_ROWS,
    use_kickoff_only_features: bool = False,
    without_features: tuple[str, ...] = NON_TRANSFERABLE_PREFIXES,
    calibrate: bool = False,
    market: str = MATCH_ODDS,
    edge_threshold: float = 0.02,
    seed: int = 0,
) -> BacktestReport:
    """Expanding-window walk-forward. Fold k trains on everything before its
    test block and is scored only on that block.

    Rows without a complete market price are kept for training but excluded from
    the market comparison: scoring the model on all matches against the market
    on the priced subset is not a comparison.
    """
    if not rows:
        raise ValueError("no feature rows to backtest")

    definition = MARKETS[market]
    labels = definition.labels
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    names = _feature_names(ordered, use_kickoff_only_features, without_features)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in ordered], dtype=float)
    y = np.array([labels.index(r.label) for r in ordered])
    prices = np.array([_market_row(r, definition) for r in ordered], dtype=float)
    payouts = np.array([_payout_row(r, definition) for r in ordered], dtype=float)

    if len(ordered) - min_train_rows < n_folds:
        raise ValueError(
            f"{len(ordered)} rows cannot support {n_folds} folds after reserving "
            f"{min_train_rows} for the first training window - reported rather than "
            "silently shrinking the window"
        )
    edges = np.linspace(min_train_rows, len(ordered), n_folds + 1).astype(int)

    folds: list[FoldResult] = []
    dropped_folds = 0
    absent_features: dict[str, int] = {}
    for start, end in itertools.pairwise(edges):
        if end <= start:
            continue
        with reported_blind_columns():
            model = _fit(x[:start], y[:start], seed=seed, calibrate=calibrate)
            # `predict_proba` is inside the same guard: SimpleImputer emits the
            # warning again from `transform`, so wrapping only the fit silences
            # half of them and looks fixed.
            probs = model.predict_proba(x[start:end])
        actual = y[start:end]
        priced = ~np.isnan(prices[start:end]).any(axis=1)
        if not priced.any():
            # No baseline to compare against in this block. Dropped and counted,
            # never scored on a different row set and presented as if it were
            # the same one.
            dropped_folds += 1
            continue

        # Which columns this fold was trained WITHOUT. A column that is entirely
        # absent from a training window is not a weak feature, it is an absent
        # one, and the model behind these numbers never saw it. sklearn already
        # knows - it emits `Skipping features without any observed values` - but
        # it says so as a stderr warning under a stack trace, which is how a
        # totals model trained with no price at all went unnoticed long enough
        # to be written up as "that book's line is unusually sharp".
        for j, name in enumerate(names):
            if bool(np.isnan(x[:start, j]).all()):
                absent_features[name] = absent_features.get(name, 0) + 1

        folds.append(
            FoldResult(
                train_rows=int(start),
                test_rows=int(end - start),
                priced_rows=int(priced.sum()),
                first_kickoff=ordered[start].kickoff.date().isoformat(),
                last_kickoff=ordered[end - 1].kickoff.date().isoformat(),
                model_log_loss=_log_loss(actual[priced], probs[priced], labels),
                model_brier=_brier(actual[priced], probs[priced]),
                market_log_loss=_log_loss(actual[priced], prices[start:end][priced], labels),
                market_brier=_brier(actual[priced], prices[start:end][priced]),
                model_log_loss_all_rows=_log_loss(actual, probs, labels),
                calibration_error=_calibration_error(actual, probs),
                uniform_log_loss=math.log(len(labels)),
                **_simulate(
                    probs[priced],
                    actual[priced],
                    payouts[start:end][priced],
                    edge_threshold=edge_threshold,
                ),
            )
        )

    return BacktestReport(
        league_key=ordered[0].league_key,
        market_key=market,
        folds=tuple(folds),
        feature_names=tuple(names),
        used_kickoff_only_features=use_kickoff_only_features,
        excluded_rows=int(np.isnan(prices).any(axis=1).sum()),
        dropped_folds=dropped_folds,
        absent_features=tuple(sorted(absent_features.items())),
    )


@contextmanager
def reported_blind_columns():
    """Silence sklearn's own all-NaN-column warning, because we now say it.

    `SimpleImputer` writes this to stderr once per fold:

        UserWarning: Skipping features without any observed values: [0 1]

    CLAUDE.md records it going unread for weeks and the fix being that
    `backtest` and `clv` say it themselves - naming the columns, the fold
    count, and the share of scored outcomes affected, which the raw warning
    does none of. Both halves shipped and only one was finished: the raw
    warning was never silenced, so `gate epl` prints five of them above a
    report that already contains the fact, and their count corresponds to
    nothing a reader can check.

    That is worse than noise. This project made a real finding by reading the
    gate's stderr, and a channel that always has something in it is a channel
    nobody reads - the same argument that took `reconcile` from 209 lines to
    the 2 that were actionable.

    Scoped to the one message, deliberately. A blanket filter would swallow
    the NEXT warning too, which is the one nobody has read yet.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Skipping features without any observed values",
            category=UserWarning,
        )
        yield


def _fit(x: np.ndarray, y: np.ndarray, *, seed: int, calibrate: bool = False):
    """Regularized multinomial logistic regression (Section 9).

    Chosen by measurement, not taste. On a held-out EPL block a gradient-boosted
    tree over these same features scored 0.9954 against the market's 0.9530;
    this pipeline scored 0.9593. Trees bin a strong continuous signal — the
    de-vigged market probability — into thresholds and then spend their capacity
    on the noisy form features. Logistic regression passes that signal through
    and learns a correction to it, which is the shape of this problem.

    On calibration: this model is fitted by maximum likelihood on the log loss
    itself, so its outputs are probabilities by construction rather than scores
    needing a second stage. `calibrate=True` adds the isotonic wrapper for
    comparison; on this data it measurably *hurt* (0.9655), which is why it is
    not the default. The per-fold calibration error is the evidence for the
    claim, so it is a measurement rather than an assertion.

    Missing values become the training median *plus an indicator column*, so
    "this team has no form history" stays distinguishable from "this team's form
    happens to sit at the median" (Section 2: insufficient data is never
    quietly proxied).
    """
    pipeline = make_pipeline(
        SimpleImputer(strategy="median", add_indicator=True),
        StandardScaler(),
        # C is low deliberately: ~2,000 training rows, 18 correlated features,
        # and outcomes that are mostly variance.
        LogisticRegression(max_iter=2000, C=0.05, random_state=seed),
    )
    if calibrate:
        # Isotonic needs its own held-out data. cv=3 splits the *training*
        # window only, so the walk-forward boundary stays intact.
        return CalibratedClassifierCV(pipeline, method="isotonic", cv=3).fit(x, y)
    return pipeline.fit(x, y)


def _feature_names(
    rows: list[FeatureRow],
    use_kickoff_only: bool,
    without: tuple[str, ...] = NON_TRANSFERABLE_PREFIXES,
) -> list[str]:
    """The model's input columns.

    `without` drops columns from the MODEL while leaving them available to the
    market baseline. That asymmetry is the point: it answers "how much does the
    model depend on this feature" without also removing the yardstick it is
    being measured against.

    **The union of every row's keys, not the first row's.** Taking them from
    `rows[0]` was correct only because `build_features` happens to emit the same
    38 keys for every row - verified across nine leagues and both markets - and
    nothing asserted that. A feature added for some rows and not others would
    have vanished from the model entirely if the first row lacked it: not
    imputed, not reported as absent, simply never a column. The union makes such
    a key a column with missing values, which the imputer handles and which
    `clv` and `predict` already report when a whole training window lacks it.
    Silently absent is the one outcome with no reader.
    """
    keys: set[str] = set()
    for row in rows:
        keys |= row.features.keys()
    names = [n for n in sorted(keys) if not n.startswith(PAYOUT_PREFIX)]
    if not use_kickoff_only:
        names = [n for n in names if not n.startswith(KICKOFF_ONLY_PREFIXES)]
    if without:
        names = [n for n in names if not n.startswith(without)]
    return names


def _value(v: float | None) -> float:
    # NaN, not zero. Zero is a measurement; NaN is the absence of one, and the
    # estimator is chosen because it understands the difference.
    return float("nan") if v is None else float(v)


def _simulate(
    probs: np.ndarray, actual: np.ndarray, payouts: np.ndarray, *, edge_threshold: float
) -> dict[str, float]:
    """One flat unit on every selection the model thinks is underpriced.

    A selection qualifies when model_probability * best_available_price exceeds
    1 + edge_threshold. The threshold exists because an edge inside the model's
    own error bars is not an edge; 2% is a starting point, not a tuned value,
    and Section 19's gate is what decides whether any of it is real.

    Flat stakes deliberately, not Kelly. Kelly sizes bets by an edge estimate,
    so a miscalibrated model compounds its own error into the stake — Section 12
    ramps fractional Kelly in gradually for that reason, and this is a
    measurement rather than a staking plan.
    """
    if len(probs) == 0:
        return {"bets": 0, "staked": 0.0, "returned": 0.0, "profit_sq": 0.0}

    expected = probs * payouts  # NaN wherever no price was on offer
    qualifies = np.nan_to_num(expected, nan=0.0) > 1.0 + edge_threshold
    prices = np.nan_to_num(payouts, nan=0.0)
    won = np.arange(probs.shape[1])[None, :] == actual[:, None]

    # Profit per unit staked: the price minus the stake on a winner, minus the
    # stake on a loser. Kept per bet, because the spread between those two
    # outcomes is the entire uncertainty of the ROI.
    profit = np.where(won, prices - 1.0, -1.0)[qualifies]
    return {
        "bets": int(qualifies.sum()),
        "staked": float(qualifies.sum()),
        "returned": float(prices[qualifies & won].sum()),
        "profit_sq": float(np.sum(profit**2)),
    }


def _payout_row(row: FeatureRow, definition) -> list[float]:
    return [
        _value(row.features.get(f"best_price_{name.lower()}")) for name in definition.outcomes
    ]


def _market_row(row: FeatureRow, definition) -> list[float]:
    return [
        _value(row.features.get(f"market_prob_{name.lower()}"))
        for name in definition.outcomes
    ]


def _log_loss(actual: np.ndarray, probs: np.ndarray, labels) -> float:
    return float(log_loss(actual, probs, labels=list(range(len(labels)))))


def _brier(actual: np.ndarray, probs: np.ndarray) -> float:
    """Multiclass Brier: squared error against the one-hot outcome, summed over
    outcomes and averaged over matches."""
    onehot = np.zeros_like(probs)
    onehot[np.arange(len(actual)), actual] = 1.0
    return float(np.mean(np.sum((probs - onehot) ** 2, axis=1)))


def _calibration_error(actual, probs, bins: int = 10) -> float:
    """Expected calibration error: the gap between predicted and observed
    frequency per confidence bucket, weighted by bucket size (Section 9's
    calibration-drift tracking).

    0.03 means that when this model says 60%, the thing happens roughly 57-63%
    of the time. It is what turns "calibrated" from a claim into a measurement.
    """
    flat_probs = probs.ravel()
    onehot = np.zeros_like(probs)
    onehot[np.arange(len(actual)), actual] = 1.0
    flat_actual = onehot.ravel()

    error = 0.0
    for low, high in itertools.pairwise(np.linspace(0.0, 1.0, bins + 1)):
        in_bin = (flat_probs > low) & (flat_probs <= high)
        if not in_bin.any():
            continue
        error += in_bin.mean() * abs(flat_probs[in_bin].mean() - flat_actual[in_bin].mean())
    return float(error)


def _weighted(folds, attribute: str) -> float:
    """Weighted by the rows the metric was actually computed on — the priced
    subset for the comparable metrics, every row for the all-rows one."""
    weight = "test_rows" if attribute.endswith("all_rows") else "priced_rows"
    total = sum(getattr(f, weight) for f in folds)
    return sum(getattr(f, attribute) * getattr(f, weight) for f in folds) / total


def _render_absences(report: BacktestReport) -> list[str]:
    """What the fold table above does not show: folds that vanished, and columns
    the reported folds never saw.

    Both are the same mistake in two places - an absence rendered as nothing at
    all. A run that asked for five folds and is shown two is a different
    experiment from the one requested, and a model trained without its price
    column is not a model with a weak price signal. Neither is an error, so
    neither raises; both are printed, because the alternative is what happened
    to La Liga totals, where three folds and two columns went missing and the
    result was written up as a fact about the bookmaker.
    """
    lines: list[str] = []
    if report.dropped_folds:
        lines += [
            "",
            (
                f"{report.dropped_folds} fold(s) dropped - no priced rows in the "
                "block, so there was no market to compare against. The table above "
                f"is {len(report.folds)} fold(s), not the number requested."
            ),
        ]
    if report.absent_features:
        lines += [
            "",
            (
                "trained WITHOUT these columns (no observed value anywhere in the "
                "training window):"
            ),
        ]
        lines += [
            f"  {name:<32} {count} of {len(report.folds)} fold(s)"
            for name, count in report.absent_features
        ]
        lines.append(
            "  An absent column is not a weak one. The numbers below come from a "
            "model that never saw it."
        )
    return lines


def render(report: BacktestReport, family_size: int = 1) -> str:
    """Log loss, both sides scored on the same priced rows."""
    lines = [
        f"Walk-forward backtest - {report.league_key}, {report.market_key}",
        f"{len(report.feature_names)} features"
        + ("  (including kickoff-only)" if report.used_kickoff_only_features else ""),
        "",
        (
            f"{'fold':>4}  {'train':>6}  {'priced':>6}  {'window':<24}"
            f"{'model':>9}{'market':>9}{'uniform':>9}"
        ),
    ]
    for i, fold in enumerate(report.folds, 1):
        lines.append(
            f"{i:>4}  {fold.train_rows:>6}  {fold.priced_rows:>6}  "
            f"{fold.first_kickoff}..{fold.last_kickoff}  "
            f"{fold.model_log_loss:9.4f}{fold.market_log_loss:9.4f}"
            f"{fold.uniform_log_loss:9.4f}"
        )

    lines += _render_absences(report)

    if report.market_log_loss is None:
        # Section 4: no measurement is reported as no measurement.
        lines += ["", "market  not measurable - no priced rows in any fold"]
        return "\n".join(lines)

    gap = report.model_log_loss - report.market_log_loss
    verdict = "beats" if report.beats_the_market else "does NOT beat"
    lines += [
        "",
        (
            f"weighted log loss   model  {report.model_log_loss:.4f}"
            f"   (Brier {report.model_brier:.4f})"
        ),
        (
            # market_brier is None under exactly the condition market_log_loss
            # is, and that one returned above.
            f"                    market {report.market_log_loss:.4f}"
            f"   (Brier {report.market_brier:.4f})"
        ),
        f"                    gap    {gap:+.4f}",
        "",
        f"The model {verdict} the de-vigged opening market on log loss.",
        (
            "Beating a uniform guess is not the bar. The market is what would have "
            "to be beaten to make money."
        ),
        "",
        (
            f"calibration error   {report.calibration_error:.4f}"
            "   (mean gap between predicted and observed frequency)"
        ),
        (
            f"all-rows log loss   {report.model_log_loss_all_rows:.4f}"
            "   (including matches with no market price - what production faces)"
        ),
    ]
    lines += ["", _render_roi(report, family_size)]
    if report.excluded_rows:
        lines.append(
            f"\n{report.excluded_rows} row(s) had no complete market price. They train "
            "the model but are excluded from the comparison above, so both sides are "
            "scored on exactly the same matches."
        )
    return "\n".join(lines)


def _render_roi(report: BacktestReport, family_size: int = 1) -> str:
    if report.roi is None:
        # Section 4: no bets placed is a finding, not a 0% return.
        return (
            "simulated betting  no selection cleared the edge threshold in any fold "
            "- no bets, which is a result rather than a zero return"
        )
    low, high = _roi_interval(report, family_size)
    excludes_zero = low > 0 or high < 0
    verdict = (
        "the interval excludes zero"
        if excludes_zero
        else "the interval includes zero, so this is not evidence of an edge"
    )
    lines = [
        f"simulated betting  {report.bets} flat unit bets at the best price on offer",
        (
            f"                   ROI {report.roi:+.2%}  95% CI "
            f"[{low:+.2%}, {high:+.2%}]  - {verdict}"
        ),
    ]
    if family_size > 1:
        lines.append(
            f"                   (Bonferroni-corrected for {family_size} searched "
            f"combinations, z={corrected_z(family_size):.3f})"
        )
    elif excludes_zero:
        # The single most likely route to a false promotion in this system, and
        # it only became visible once there were nine leagues to search.
        #
        # A 95% interval is a statement about ONE test. Nine leagues times two
        # markets is ~18 tests, and about one of those clears a 95% bar on noise
        # alone. It showed up on the first nine-league run: Ligue 1 came back
        # [-9.29%, -0.02%], excluding zero on the LOSING side — which is what an
        # accident looks like when it lands on the wrong tail.
        lines += [
            "                   NOTE: uncorrected, so this is one test among",
            "                   however many combinations were searched. Re-run",
            "                   with --family-size N to correct it.",
        ]
    return NEWLINE.join(lines)


def _roi_interval(report: BacktestReport, family_size: int = 1) -> tuple[float, float]:
    """Normal-approximation interval on profit per unit staked.

    Computed from the per-bet profit spread, which is wide: a winner at 4.0
    returns +3 and a loser returns -1, so even a large sample of small edges
    carries real uncertainty. Reported with two caveats that Section 19 must not
    forget — bets on the same match are correlated, so this interval is if
    anything still too narrow, and a normal approximation to a heavily skewed
    payout distribution is an approximation. It is a floor on the uncertainty,
    never a certificate.
    """
    n = sum(f.bets for f in report.folds)
    if n < 2:
        return float("-inf"), float("inf")
    total_profit = sum(f.returned - f.staked for f in report.folds)
    mean = total_profit / n
    variance = max((sum(f.profit_sq for f in report.folds) - n * mean**2) / (n - 1), 0.0)
    margin = corrected_z(family_size) * math.sqrt(variance / n)
    return mean - margin, mean + margin


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Walk-forward backtest.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument(
        "--market", default=MATCH_ODDS, choices=sorted(MARKETS),
        help="which market to model (default: match odds)",
    )
    parser.add_argument(
        "--use-kickoff-only-features",
        action="store_true",
        help="include closing-line features: only honest for a bet placed AT the close",
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="wrap the model in isotonic calibration (measurably worse here; see _fit)",
    )
    parser.add_argument(
        "--family-size",
        type=int,
        # Counted from the search SPACE, not defaulted to 1 and left to a human
        # to remember. `paper.family_size_for`'s own docstring names the flag as
        # the flaw - "a number a human has to remember, and the single run where
        # it is forgotten is the run that promotes noise" - and the gate was
        # taught to count it while this, the command that produced every
        # published interval in CLAUDE.md, went on defaulting to no correction
        # at all. It printed a warning, which is a request that someone re-run
        # it rather than a correction.
        #
        # The flag still overrides, for a deliberately narrower search.
        default=family_size_for(load_registry()),
        help=(
            "how many league/market combinations were searched. The ROI "
            "interval is Bonferroni-corrected by this. Defaults to the whole "
            "search space (registered leagues x modelled markets), because a "
            "search that was made counts whether or not this run made it"
        ),
    )
    parser.add_argument(
        "--without", nargs="*", default=list(NON_TRANSFERABLE_PREFIXES),
        help=(
            "feature name prefixes hidden from the MODEL while the market "
            "baseline keeps them. Defaults to the features that do not survive "
            "the trip to a live board; pass with no arguments to hide nothing"
        ),
    )
    parser.add_argument(
        "--benchmark", default=BENCHMARK_BOOK,
        help=(
            "which book supplies market_prob_*. Only useful as a book that also "
            "exists in the live board, or the feature is absent at prediction time"
        ),
    )
    parser.add_argument(
        "--edge-threshold", type=float, default=0.02,
        help="minimum model edge over the best available price before simulating a bet",
    )
    args = parser.parse_args(argv)

    with db.connect() as conn:
        matches, odds = db.load_training_matches(conn, args.league, market_key=args.market)
    if not matches:
        print(f"No historical matches for {args.league!r}. Run backfill first.")
        return 1

    rows = build_features(matches, odds, market=args.market, benchmark=args.benchmark)
    report = walk_forward(
        rows,
        market=args.market,
        n_folds=args.folds,
        without_features=tuple(args.without),
        edge_threshold=args.edge_threshold,
        use_kickoff_only_features=args.use_kickoff_only_features,
        calibrate=args.calibrate,
    )
    print(render(report, family_size=args.family_size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
