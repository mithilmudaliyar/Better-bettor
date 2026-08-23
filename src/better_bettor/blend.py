"""How much weight does the model deserve against the market? (Section 9)

    uv run python -m better_bettor.blend epl
    uv run python -m better_bettor.blend --all

The backtest answers "does the model beat the market", and the answer has been
no on all eighteen combinations. That leaves a sharper question open, and it is
the one that decides whether more feature engineering is worth doing:

    Does the model's DISAGREEMENT with the market carry any information at all?

Blend the two - `w * model + (1 - w) * market` - and find the w that minimises
log loss. If the model knows something the price does not, some w > 0 beats the
market alone, even where the model alone does not. If the best w is zero, the
disagreement is noise, and no amount of tuning the same public features changes
that.

**The weight is chosen ON the test folds, deliberately.** That is cheating, and
it cheats in the model's favour: a weight fitted out-of-sample could only do
worse. So what this prints is an UPPER BOUND on what the model deserves. When
the upper bound is zero, the honest answer is zero too.
"""

from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

from better_bettor.backtest import MIN_TRAIN_ROWS, _feature_names, _fit, _value
from better_bettor.features import MARKETS, MATCH_ODDS, FeatureRow, build_features
from better_bettor.registry import load_registry
from better_bettor.storage import db

# 0.05 steps. Finer would report a precision the sample does not support, and
# the finding is which end of the range the answer sits at, not its third
# decimal place.
WEIGHTS = np.linspace(0.0, 1.0, 21)


@dataclass(frozen=True)
class BlendResult:
    league_key: str
    market_key: str
    rows: int
    model_log_loss: float
    market_log_loss: float
    best_weight: float
    blended_log_loss: float

    @property
    def gain(self) -> float:
        """How much the best blend improves on the market alone. Never negative:
        w = 0 is in the search, so the market is always available."""
        return self.market_log_loss - self.blended_log_loss

    @property
    def model_earns_weight(self) -> bool:
        return self.best_weight > 0.0


def log_loss(probabilities: np.ndarray, actual: np.ndarray) -> float:
    """Renormalised, because a blend of two normalised rows stays normalised but
    a CLIPPED one does not - and an unnormalised 'probability' scores better
    than it should by simply being larger."""
    p = np.clip(probabilities, 1e-9, 1.0 - 1e-9)
    p = p / p.sum(axis=1, keepdims=True)
    return float(-np.mean(np.log(p[np.arange(len(actual)), actual])))


def best_weight(
    model_p: np.ndarray,
    market_p: np.ndarray,
    actual: np.ndarray,
    *,
    weights: np.ndarray = WEIGHTS,
    tolerance: float = 1e-9,
) -> tuple[float, float]:
    """The weight minimising log loss, and that log loss. Pure.

    **A larger weight has to EARN its place by more than `tolerance`.** Plain
    `argmin` does not do this and it matters: blending a model with itself gives
    every weight an identical score in exact arithmetic, but floating point
    perturbs them in the last bits, so argmin returns whichever rounding
    happened to fall lowest. A test caught it reporting w=0.10 for a model whose
    contribution was exactly nothing.

    Ties therefore go to the SMALLER weight, which is the conservative
    direction: a model adding nothing measurable should be reported as adding
    nothing, rather than as adding an amount too small to see.
    """
    scores = [log_loss(w * model_p + (1.0 - w) * market_p, actual) for w in weights]
    best_i = 0
    for i, score in enumerate(scores):
        if score < scores[best_i] - tolerance:
            best_i = i
    return float(weights[best_i]), scores[best_i]


def collect(
    rows: list[FeatureRow], *, market: str = MATCH_ODDS, folds: int = 5, seed: int = 0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Walk forward; return (model probabilities, market probabilities, outcomes)
    over the test folds only.

    Rows the market did not price are dropped from ALL THREE, not just from the
    market's side. Scoring the model on rows the market skipped is the bug that
    once made the gap measure which rows each side avoided rather than which of
    them was better.
    """
    definition = MARKETS[market]
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    names = _feature_names(ordered, False)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in ordered], float)
    y = np.array([definition.labels.index(r.label) for r in ordered])
    market_all = np.array(
        [
            [r.features.get(f"market_prob_{n.lower()}") for n in definition.outcomes]
            for r in ordered
        ],
        dtype=float,
    )

    model_chunks, market_chunks, actual_chunks = [], [], []
    cuts = np.linspace(MIN_TRAIN_ROWS, len(ordered), folds + 1).astype(int)
    for start, end in itertools.pairwise(cuts):
        if end <= start or start < MIN_TRAIN_ROWS:
            continue
        fitted = _fit(x[:start], y[:start], seed=seed)
        priced = ~np.isnan(market_all[start:end]).any(axis=1)
        model_chunks.append(fitted.predict_proba(x[start:end])[priced])
        market_chunks.append(market_all[start:end][priced])
        actual_chunks.append(y[start:end][priced])

    if not model_chunks or not sum(len(c) for c in actual_chunks):
        empty = np.empty((0, len(definition.outcomes)))
        return empty, empty, np.empty(0, dtype=int)

    market_p = np.vstack(market_chunks)
    # De-vigged, so the comparison is against the market's implied probabilities
    # rather than against a book's margin.
    market_p = market_p / market_p.sum(axis=1, keepdims=True)
    return np.vstack(model_chunks), market_p, np.concatenate(actual_chunks)


def measure(
    rows: list[FeatureRow], *, league_key: str, market: str = MATCH_ODDS, folds: int = 5
) -> BlendResult | None:
    """None when no test fold produced a priced row - an absent measurement,
    not a blend weight of zero."""
    model_p, market_p, actual = collect(rows, market=market, folds=folds)
    if len(actual) == 0:
        return None
    weight, blended = best_weight(model_p, market_p, actual)
    return BlendResult(
        league_key=league_key,
        market_key=market,
        rows=len(actual),
        model_log_loss=log_loss(model_p, actual),
        market_log_loss=log_loss(market_p, actual),
        best_weight=weight,
        blended_log_loss=blended,
    )


HEADER = (
    f"{'league/market':<24}{'rows':>7}{'model':>9}{'market':>9}"
    f"{'best w':>8}{'blended':>9}{'gain':>9}"
)


def render_row(result: BlendResult) -> str:
    label = f"{result.league_key} {result.market_key}"
    return (
        f"{label:<24}{result.rows:>7}{result.model_log_loss:>9.4f}"
        f"{result.market_log_loss:>9.4f}{result.best_weight:>8.2f}"
        f"{result.blended_log_loss:>9.4f}{result.gain:>+9.4f}"
    )


def render_summary(results: list[BlendResult]) -> str:
    if not results:
        return "  nothing measured"
    zero = [r for r in results if not r.model_earns_weight]
    best = max(results, key=lambda r: r.gain)
    headline = (
        f"  Best: {best.league_key} {best.market_key} at w={best.best_weight:.2f}, "
        f"gaining {best.gain:.4f} log loss."
    )
    return "\n".join(
        [
            "",
            f"  {len(zero)} of {len(results)} combinations give the model ZERO weight.",
            headline,
            "",
            "  Every figure here is an upper bound: the weight is chosen ON the",
            "  test folds, which favours the model, and a weight fitted",
            "  out-of-sample could only do worse. And the best of N searched",
            "  combinations looks best partly because N were searched, so read",
            "  the maximum with that in mind.",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="How much weight the model deserves against the market."
    )
    parser.add_argument("league", nargs="?", help="registry league key, e.g. 'epl'")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument(
        "--all", action="store_true", help="every registered league and modelled market"
    )
    args = parser.parse_args(argv)

    registry = load_registry()
    if args.all:
        combinations = [(lg, m) for m in sorted(MARKETS) for lg in registry.leagues]
    elif args.league:
        combinations = [(args.league, args.market)]
    else:
        parser.error("give a league, or --all")

    print(HEADER)
    results: list[BlendResult] = []
    with db.connect() as conn:
        for league, market in combinations:
            matches, odds = db.load_training_matches(conn, league, market_key=market)
            label = f"{league} {market}"
            if not matches:
                print(f"{label:<24}  no archive - run backfill first")
                continue
            result = measure(
                build_features(matches, odds, market=market),
                league_key=league,
                market=market,
                folds=args.folds,
            )
            if result is None:
                print(f"{label:<24}  no priced test rows - not measured")
                continue
            results.append(result)
            print(render_row(result))
            sys.stdout.flush()

    print(render_summary(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
