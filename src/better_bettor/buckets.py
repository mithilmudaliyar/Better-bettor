"""Performance by odds bucket (Section 14).

    uv run python -m better_bettor.buckets epl
    uv run python -m better_bettor.buckets epl --source paper

"Extreme odds means extreme variance" is an impression until it is a table. This
is the table: every settled bet grouped by the decimal price it was taken at,
with win rate, unit ROI, sample size, and - the part that does the real work - a
calibration check asking whether the bucket's actual win rate matched what the
model's own stated probabilities implied.

It does double duty, which is why Section 14 wants it broken out rather than
aggregated:

  - **A risk profile.** Longshots swing hard, and a strategy whose return comes
    entirely from one bucket is a different animal from one that earns evenly.
  - **A calibration diagnostic.** A bucket whose actual win rate is far from its
    predicted probability is a miscalibration signal even when the aggregate
    looks fine, because opposite errors in different buckets cancel in the
    aggregate and stay visible here.

**Two sources, always labelled.** The paper ledger is what Section 19 grades,
and it is empty until Phase B stakes something. The archive walk-forward has
years of simulated bets. They are different things, and the report says which it
read rather than letting a reader assume.
"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

from better_bettor.backtest import (
    MIN_TRAIN_ROWS,
    _feature_names,
    _fit,
    _payout_row,
    _value,
)
from better_bettor.features import MARKETS, MATCH_ODDS, FeatureRow, build_features
from better_bettor.paper import Result
from better_bettor.storage import db

# Section 14 wants the cutoffs configurable, and these are a starting point
# rather than a tuned answer. Boundaries are on decimal odds, half-open
# [low, high), so a price belongs to exactly one bucket.
DEFAULT_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("heavy favourite", 1.0, 1.50),
    ("moderate favourite", 1.50, 1.90),
    ("pick'em", 1.90, 2.30),
    ("moderate underdog", 2.30, 4.00),
    ("longshot", 4.00, math.inf),
)

# Below this a bucket's win rate is noise. Section 15 depends on it: a tier
# cannot be called high-confidence on a sample that could not have shown it was
# wrong.
MIN_BUCKET_SAMPLE = 100


@dataclass(frozen=True)
class Bet:
    """One settled wager, reduced to what the bucket table needs."""

    price: float
    predicted_probability: float
    won: bool


@dataclass(frozen=True)
class BucketStats:
    name: str
    low: float
    high: float
    bets: int
    wins: int
    staked: float
    returned: float
    predicted_mean: float | None

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.bets if self.bets else None

    @property
    def roi(self) -> float | None:
        return (self.returned - self.staked) / self.staked if self.staked > 0 else None

    @property
    def calibration_gap(self) -> float | None:
        """Actual win rate minus the probability the model claimed.

        Positive means the model was too pessimistic in this bucket, negative
        too optimistic. None when either side is unmeasured - never 0.0, which
        would read as perfect calibration on no evidence.
        """
        if self.win_rate is None or self.predicted_mean is None:
            return None
        return self.win_rate - self.predicted_mean

    @property
    def trustworthy(self) -> bool:
        """Whether this bucket has enough bets for its numbers to mean anything.

        Section 15 reads this: a confidence tier has to have earned its label on
        a real sample, and a bucket that could not have revealed a problem has
        not cleared anything.
        """
        return self.bets >= MIN_BUCKET_SAMPLE

    @property
    def label(self) -> str:
        if not self.bets:
            return "no bets in this bucket"
        if not self.trustworthy:
            return f"insufficient sample ({self.bets} < {MIN_BUCKET_SAMPLE})"
        gap = self.calibration_gap
        if gap is None:
            return "calibration not measurable"
        if abs(gap) <= 0.02:
            return "calibrated"
        return "model too optimistic" if gap < 0 else "model too pessimistic"


def bucket_for(
    price: float, buckets: tuple[tuple[str, float, float], ...] = DEFAULT_BUCKETS
) -> str | None:
    """The bucket a price belongs to, or None if it falls outside every band.

    None rather than a nearest match: a price below the first boundary is not a
    heavy favourite, it is a price the bands do not cover, and silently
    absorbing it would hide a gap in the configuration.
    """
    for name, low, high in buckets:
        if low <= price < high:
            return name
    return None


def summarize(
    bets: list[Bet], *, buckets: tuple[tuple[str, float, float], ...] = DEFAULT_BUCKETS
) -> tuple[list[BucketStats], int]:
    """Bucket stats plus a count of bets no bucket covered.

    The uncovered count is returned rather than swallowed. A table that silently
    drops 12% of the bets describes a strategy nobody ran.
    """
    grouped: dict[str, list[Bet]] = {name: [] for name, _, _ in buckets}
    uncovered = 0
    for bet in bets:
        name = bucket_for(bet.price, buckets)
        if name is None:
            uncovered += 1
            continue
        grouped[name].append(bet)

    stats = []
    for name, low, high in buckets:
        members = grouped[name]
        wins = sum(1 for b in members if b.won)
        stats.append(
            BucketStats(
                name=name,
                low=low,
                high=high,
                bets=len(members),
                wins=wins,
                # One flat unit per bet, matching the backtest's simulation, so
                # ROI here and ROI there are the same statistic.
                staked=float(len(members)),
                returned=float(sum(b.price for b in members if b.won)),
                predicted_mean=(
                    float(np.mean([b.predicted_probability for b in members]))
                    if members
                    else None
                ),
            )
        )
    return stats, uncovered


# --------------------------------------------------------------------------
# Where the bets come from
# --------------------------------------------------------------------------


def bets_from_paper(rows: list[dict]) -> list[Bet]:
    """Settled, staked predictions from the live ledger.

    Zero-stake Phase A rows are excluded: they are observations, not wagers, and
    a bucket ROI computed over them would divide by a stake nobody risked. Voids
    too - a returned stake is not a resolved bet.
    """
    return [
        Bet(
            price=float(row["odds_at_prediction"]),
            predicted_probability=float(row["predicted_probability"]),
            won=row["result"] == Result.WON.value,
        )
        for row in rows
        if float(row["stake"]) > 0 and row["result"] != Result.VOID.value
    ]


def bets_from_archive(
    rows: list[FeatureRow],
    *,
    market: str = MATCH_ODDS,
    folds: int = 5,
    edge_threshold: float = 0.02,
    seed: int = 0,
) -> list[Bet]:
    """Walk forward and collect every bet the simulator would have placed.

    The same selection rule the backtest uses - back an outcome when the model
    thinks its price is generous by more than the threshold - so this table
    describes the strategy that was actually measured, not a different one.
    """
    definition = MARKETS[market]
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    names = _feature_names(ordered, False)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in ordered], float)
    y = np.array([definition.labels.index(r.label) for r in ordered])
    payouts = np.array([_payout_row(r, definition) for r in ordered], float)

    out: list[Bet] = []
    cuts = np.linspace(MIN_TRAIN_ROWS, len(ordered), folds + 1).astype(int)
    for start, end in itertools.pairwise(cuts):
        if end <= start or start < MIN_TRAIN_ROWS:
            continue
        model = _fit(x[:start], y[:start], seed=seed)
        probs = model.predict_proba(x[start:end])
        for offset, row_probs in enumerate(probs):
            actual = y[start + offset]
            for i, price in enumerate(payouts[start + offset]):
                if math.isnan(price) or row_probs[i] * price <= 1.0 + edge_threshold:
                    continue
                out.append(
                    Bet(
                        price=float(price),
                        predicted_probability=float(row_probs[i]),
                        won=(i == actual),
                    )
                )
    return out


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _pct(value: float | None, width: int) -> str:
    return "n/a".rjust(width) if value is None else f"{value:+.2%}".rjust(width)


def render(
    stats: list[BucketStats],
    *,
    league_key: str,
    market_key: str,
    source: str,
    uncovered: int = 0,
    scope: str | None = None,
) -> str:
    """`scope` names a roll-up that is not one league and one market.

    The dashboard pools every reported market and had to pass the pair
    something, so it passed "all reported" twice and the heading stuttered -
    a label a reader can just as easily take for a league called "all
    reported". Pooled is a fact about the table, not a value of either key.
    """
    header = (
        f"  {'bucket':<20}{'price':>14}{'bets':>7}{'win%':>8}"
        f"{'implied':>9}{'gap':>9}{'ROI':>9}   note"
    )
    lines = [
        f"Odds-bucket performance - {scope or f'{league_key}, {market_key}'}",
        f"  measured on: {source}",
        "",
        header,
    ]
    for s in stats:
        high = "inf" if s.high == math.inf else f"{s.high:.2f}"
        band = f"{s.low:.2f}-{high}"
        win = "n/a".rjust(8) if s.win_rate is None else f"{s.win_rate:.1%}".rjust(8)
        implied = (
            "n/a".rjust(9)
            if s.predicted_mean is None
            else f"{s.predicted_mean:.1%}".rjust(9)
        )
        lines.append(
            f"  {s.name:<20}{band:>14}{s.bets:>7}{win}{implied}"
            f"{_pct(s.calibration_gap, 9)}{_pct(s.roi, 9)}   {s.label}"
        )

    total = sum(s.bets for s in stats)
    lines += ["", f"  {total} bet(s) bucketed"]
    if uncovered:
        # Never silently dropped: a table missing part of the strategy describes
        # a strategy nobody ran.
        lines.append(
            f"  {uncovered} bet(s) fell outside every configured band and are "
            "NOT in the table above"
        )
    if not total:
        lines += [
            "",
            "  Nothing to bucket. That is an absence of settled bets, not a",
            "  result - the table cannot say anything about a strategy that has",
            "  not placed one.",
        ]
        return "\n".join(lines)

    thin = [s for s in stats if s.bets and not s.trustworthy]
    if thin:
        lines.append(
            f"  {len(thin)} bucket(s) below the {MIN_BUCKET_SAMPLE}-bet minimum: "
            + ", ".join(s.name for s in thin)
        )
    bad = [s for s in stats if s.trustworthy and "too" in s.label]
    if bad:
        lines += [
            "",
            "  Miscalibrated buckets - Section 14 says these belong in the",
            "  Section 10 overfit review as well:",
        ]
        lines += [f"    {s.name}: {s.label}, gap {s.calibration_gap:+.2%}" for s in bad]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Section 14 odds-bucket analysis.")
    parser.add_argument("league")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument(
        "--source",
        default="archive",
        choices=("archive", "paper"),
        help="'archive' walks the historical simulation; 'paper' reads the live "
        "ledger, which is empty until Phase B stakes something",
    )
    parser.add_argument("--folds", type=int, default=5)
    args = parser.parse_args(argv)

    with db.connect() as conn:
        if args.source == "paper":
            bets = bets_from_paper(
                db.settled_predictions(conn, args.league, args.market)
            )
            source = "the live paper ledger"
        else:
            matches, odds = db.load_training_matches(
                conn, args.league, market_key=args.market
            )
            if not matches:
                print(f"No archive for {args.league!r}. Run backfill first.")
                return 1
            bets = bets_from_archive(
                build_features(matches, odds, market=args.market),
                market=args.market,
                folds=args.folds,
            )
            source = f"the archive walk-forward ({len(matches)} matches)"

    stats, uncovered = summarize(bets)
    print(
        render(
            stats,
            league_key=args.league,
            market_key=args.market,
            source=source,
            uncovered=uncovered,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
