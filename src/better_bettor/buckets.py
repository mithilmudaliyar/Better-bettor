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
from better_bettor.odds import probability_points
from better_bettor.paper import Result
from better_bettor.status import first_observation_per_outcome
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

# How large a calibration gap has to be before it is worth testing at all.
CALIBRATION_TOLERANCE = 0.02

# ...and how many standard errors it must then clear before it is called a
# miscalibration and sent to the Section 10 overfit review.
#
# 2.576 is a two-sided 95% bar Bonferroni-corrected for the five default bands,
# because a reader sees all five at once and the largest of five is where a
# maximum tends to land. Every other gate in this project reasons this way -
# `backtest --family-size`, `champion`'s paired bootstrap, Section 19's
# interval excluding zero - and this one compared a gap to a flat 2% with a
# 100-row floor. At n=100 and p=0.5 the standard error IS 5%, so a 2% gap there
# is 0.4 sigma and was being labelled "model too optimistic".
CALIBRATION_Z = 2.576


@dataclass(frozen=True)
class Bet:
    """One settled wager, reduced to what the bucket table needs."""

    price: float
    predicted_probability: float
    won: bool
    # Did the selection rule actually back this outcome? Every sample this
    # module has ever been handed was already filtered to the backed ones -
    # `bets_from_paper` keeps `stake > 0`, `bets_from_archive` kept
    # `probability * price > 1 + threshold` - and the calibration gap measured
    # on that subset is negative by construction, for any model, including a
    # perfectly calibrated one. Selecting on "the model is above the market"
    # selects on the model's positive noise.
    selected: bool = True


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
    def sample_note(self) -> str:
        """What can honestly be said about a bucket of BACKED outcomes.

        Not calibration - that is `label`, and it belongs to an unselected
        sample. This column used to carry the calibration verdict and so read
        "model too optimistic" on every band of every league, because backing
        an outcome means the model was above the market on it.

        Blank when the sample is adequate: the row already carries the numbers,
        and inventing a sentence to fill a column is how the verdict got there.
        """
        if not self.bets:
            return "no bets in this bucket"
        if not self.trustworthy:
            return f"insufficient sample ({self.bets} < {MIN_BUCKET_SAMPLE})"
        return ""

    @property
    def label(self) -> str:
        if not self.bets:
            return "no bets in this bucket"
        if not self.trustworthy:
            return f"insufficient sample ({self.bets} < {MIN_BUCKET_SAMPLE})"
        gap = self.calibration_gap
        if gap is None:
            return "calibration not measurable"
        if abs(gap) <= CALIBRATION_TOLERANCE:
            return "calibrated"
        z = self.calibration_z
        if z is None or abs(z) < CALIBRATION_Z:
            # Large enough to notice, not large enough to tell from noise at
            # this sample size. Its own state rather than rounded into either
            # neighbour: "within noise" is not "calibrated", and it is
            # certainly not a finding for the overfit review.
            return (
                f"gap {probability_points(gap, places=2)} is within "
                f"noise ({self.bets} outcome(s))"
            )
        return "model too optimistic" if gap < 0 else "model too pessimistic"

    @property
    def calibration_z(self) -> float | None:
        """The gap in standard errors of the observed rate.

        None when it cannot be formed - no bets, or an observed rate pinned at
        0 or 1, where the binomial standard error is 0 and the ratio is not a
        number. None blocks the miscalibration label exactly as a small z does,
        for the reason `Criterion.met` and `Breaker.tripped` already carry: an
        absent measurement is not a measurement of absence.
        """
        gap = self.calibration_gap
        if gap is None or not self.bets:
            return None
        observed = self.win_rate
        if observed is None or observed <= 0.0 or observed >= 1.0:
            return None
        standard_error = math.sqrt(observed * (1.0 - observed) / self.bets)
        if standard_error == 0.0:
            return None
        return gap / standard_error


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


def bets_from_paper(rows: list[dict], *, include_unbacked: bool = False) -> list[Bet]:
    """Settled predictions from the live ledger.

    Zero-stake rows are excluded by default: they are observations, not wagers,
    and a bucket ROI computed over them would divide by a stake nobody risked.
    Voids too - a returned stake is not a resolved bet.

    `include_unbacked` keeps the unstaked ones, marked `selected=False`, for
    the CALIBRATION half. **A stake IS the selection**: Phase B stakes only
    where the model thinks the price is wrong in its favour, so the staked rows
    are the ones where the model is above the market and their calibration gap
    is negative whatever the model does. The archive path had exactly this
    defect and reported "model too optimistic" on all five bands of every
    league; this is the same sample, one phase later, and Phase A's ledger
    already holds the unstaked rows because `predict` logs every outcome.
    """
    return [
        Bet(
            price=float(row["odds_at_prediction"]),
            predicted_probability=float(row["predicted_probability"]),
            won=row["result"] == Result.WON.value,
            selected=float(row["stake"]) > 0,
        )
        for row in rows
        if row["result"] != Result.VOID.value
        and (include_unbacked or float(row["stake"]) > 0)
    ]


def bets_from_archive(
    rows: list[FeatureRow],
    *,
    market: str = MATCH_ODDS,
    folds: int = 5,
    edge_threshold: float = 0.02,
    seed: int = 0,
    include_unbacked: bool = False,
) -> list[Bet]:
    """Walk forward and collect every bet the simulator would have placed.

    The same selection RULE the backtest uses - back an outcome when the model
    thinks its price is generous by more than the threshold - but deliberately
    not the same row set, and the difference is large enough to state.

    `backtest._simulate` is handed `probs[priced]`: only rows where the
    BENCHMARK book published a price for every outcome, because its job is a
    like-for-like comparison against that book and CLAUDE.md records what
    happens otherwise ("the model was scored on every test row while the market
    was scored only on the rows it priced"). It drops whole folds for the same
    reason. This has no baseline to protect - Section 14 asks how the strategy
    behaves per price band, not whether it beat a book - so it keeps every row
    that carries a best available price.

    Measured on epl h2h, 2026-08-28: **7,888 bets here against 5,205 in the
    backtest**, the extra 2,683 on matches the benchmark book never priced.
    Neither number is wrong and this docstring used to claim they were the same
    one. The wider set is also the closer of the two to production: Pinnacle is
    not on the live board at all, so `predict` bets on exactly the matches a
    benchmark-priced restriction would throw away.

    `render` states the basis so the two reconcile on sight rather than looking
    like one metric with two values.

    `include_unbacked` also returns the outcomes the rule passed over, marked
    `selected=False`. They are not bets and never enter the ROI or win-rate
    columns; they exist so the CALIBRATION half of Section 14 has an unselected
    sample to be measured on. Without them every bucket reads "model too
    optimistic" whatever the model does, because backing an outcome means
    the model is above the market on it.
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
                if math.isnan(price):
                    continue
                backed = row_probs[i] * price > 1.0 + edge_threshold
                if not backed and not include_unbacked:
                    continue
                out.append(
                    Bet(
                        price=float(price),
                        predicted_probability=float(row_probs[i]),
                        won=(i == actual),
                        selected=backed,
                    )
                )
    return out


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _pct(value: float | None, width: int) -> str:
    """A ratio: ROI is profit over stake, and a percentage is what it is."""
    return "n/a".rjust(width) if value is None else f"{value:+.2%}".rjust(width)


def _gap(value: float | None, width: int) -> str:
    """A calibration gap is observed rate MINUS claimed rate - a difference
    between two probabilities, so points and not per cent.

    It was rendering as `-4.42%`, which invites a reader to take it for a
    relative error of four per cent rather than four points of probability, on
    the table Section 14 uses to decide whether a price band behaves as the
    model claims. Same defect as `confidence`'s edge, whose own helper says
    "every render site dropped it" - and this was a render site in another
    file, so the helper moved to `odds` where both can reach it.
    """
    return (
        "n/a".rjust(width)
        if value is None
        else probability_points(value, places=2).rjust(width)
    )


def render(
    stats: list[BucketStats],
    *,
    league_key: str,
    market_key: str,
    source: str,
    uncovered: int = 0,
    scope: str | None = None,
    calibration: list[BucketStats] | None = None,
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
            (
                f"  {s.name:<20}{band:>14}{s.bets:>7}{win}{implied}"
                f"{_gap(s.calibration_gap, 9)}{_pct(s.roi, 9)}   {s.sample_note}"
            ).rstrip()
        )

    total = sum(s.bets for s in stats)
    lines += ["", f"  {total} bet(s) bucketed"]
    if source.startswith("the archive walk-forward"):
        # The backtest's own bet count is smaller and always will be: it
        # simulates on `probs[priced]` only, because it owes a like-for-like
        # comparison to the benchmark book. This table owes none, so it keeps
        # every row with a best available price - 7,888 against 5,205 on epl
        # h2h. Two populations, one word, and without this line they read as
        # one metric with two values.
        lines += [
            "  (every row with a best available price - the backtest's ROI",
            "  counts only rows the BENCHMARK book priced, so its bet count is",
            "  smaller. Same rule, different population, neither wrong.)",
        ]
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
        return _with_calibration(lines, calibration)

    thin = [s for s in stats if s.bets and not s.trustworthy]
    if thin:
        lines.append(
            f"  {len(thin)} bucket(s) below the {MIN_BUCKET_SAMPLE}-bet minimum: "
            + ", ".join(s.name for s in thin)
        )
    return _with_calibration(lines, calibration)


def _with_calibration(
    lines: list[str], calibration: list[BucketStats] | None
) -> str:
    """Section 14's calibration half, appended to whatever came before it.

    Its own function because `render` has two exits and both need it. The
    early one - no bets to bucket - used to return before this section, so
    a market with no stakes reported no calibration either. In Phase A that
    is always the case and always wrong: nothing is staked by construction,
    while `predict` logs every outcome, so the unselected sample is the only
    one that exists and it is exactly the one this section wants.
    """
    # Section 14's calibration half, and the sample it has to be measured on.
    #
    # The table above describes the STRATEGY, so it is bucketed over outcomes
    # the strategy backed. A calibration gap on that subset is negative by
    # construction - backing an outcome means the model is above the market on
    # it, so the sample is selected on the model's positive noise and a
    # perfectly calibrated model shows the same thing. CLAUDE.md already says
    # exactly this about the same selection rule: "the bets are a sample of the
    # model's largest positive errors - and the market being right in that
    # sample is the finding."
    #
    # This panel used to route every such bucket to the Section 10 overfit
    # review, on all five bands of every league, which sends a reader hunting
    # for a model defect that is really the selection rule.
    if calibration is None:
        lines += [
            "",
            "  Calibration is NOT graded here. Every row above is an outcome the",
            "  strategy backed, so the model was above the market on it - the gap",
            "  column is selected on the model's positive noise and reads negative",
            "  whatever the model does. Grading it needs an unselected sample.",
        ]
        return "\n".join(lines)

    lines += [
        "",
        (
            "  Calibration, on EVERY priced outcome and not only the backed "
            f"ones ({sum(c.bets for c in calibration)} outcome(s))."
        ),
        "  A different denominator from the table above, and the only one that",
        "  can show a miscalibration rather than the selection rule:",
        "",
        f"  {'bucket':<20}{'outcomes':>10}{'implied':>9}{'actual':>9}{'gap':>9}",
    ]
    for c in calibration:
        actual = "n/a".rjust(9) if c.win_rate is None else f"{c.win_rate:.1%}".rjust(9)
        implied = (
            "n/a".rjust(9)
            if c.predicted_mean is None
            else f"{c.predicted_mean:.1%}".rjust(9)
        )
        lines.append(
            f"  {c.name:<20}{c.bets:>10}{implied}{actual}{_gap(c.calibration_gap, 9)}"
        )

    bad = [c for c in calibration if c.trustworthy and "too" in c.label]
    if bad:
        lines += [
            "",
            "  Miscalibrated buckets - Section 14 says these belong in the",
            "  Section 10 overfit review as well:",
        ]
        lines += [
            f"    {c.name}: {c.label}, gap "
            f"{probability_points(c.calibration_gap, places=2)}"
            for c in bad
        ]
    else:
        lines += ["", "  No bucket is miscalibrated on the unselected sample."]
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
        calibration = None
        if args.source == "paper":
            # A stake IS the selection, so the calibration half is graded on
            # every settled outcome and the strategy table on the staked ones.
            # Phase A logs both - `predict` records every outcome at stake
            # zero - so the unselected sample exists from the first tick.
            rows = db.settled_predictions(conn, args.league, args.market)
            # Money from ROWS, calibration from OBSERVATIONS. Two stakes on one
            # outcome at two prices are two real bets for the bankroll; they
            # are one observation of whether the model was right, and a curve
            # built from rows is weighted by how volatile each fixture was
            # rather than by how often the model was right. The same split
            # `status` and `dashboard._standing` already make - this is its
            # fourth location, and the calibration one CLAUDE.md calls "the
            # worse half".
            bets = bets_from_paper(rows)
            observations = bets_from_paper(
                first_observation_per_outcome(rows), include_unbacked=True
            )
            calibration = summarize(observations)[0] if observations else None
            source = "the live paper ledger"
        else:
            matches, odds = db.load_training_matches(
                conn, args.league, market_key=args.market
            )
            if not matches:
                print(f"No archive for {args.league!r}. Run backfill first.")
                return 1
            # One walk-forward, two samples. The fits are the expensive part
            # and they are shared: the backed outcomes grade the strategy, all
            # of them grade the calibration.
            every = bets_from_archive(
                build_features(matches, odds, market=args.market),
                market=args.market,
                folds=args.folds,
                include_unbacked=True,
            )
            bets = [b for b in every if b.selected]
            calibration, _ = summarize(every)
            source = f"the archive walk-forward ({len(matches)} matches)"

    stats, uncovered = summarize(bets)
    print(
        render(
            stats,
            league_key=args.league,
            market_key=args.market,
            calibration=calibration,
            source=source,
            uncovered=uncovered,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
