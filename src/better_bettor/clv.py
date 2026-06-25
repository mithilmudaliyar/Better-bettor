"""Closing-line value: does the line move toward our picks? (Section 19)

    uv run python -m better_bettor.clv epl

CLV is Section 19's *primary* promotion criterion, ahead of ROI, and for a good
reason: ROI on a few thousand bets is mostly variance, while beating the closing
line is a direct statement that the model knew something the market had not yet
priced. A model with real edge shows CLV long before the P&L separates from
noise. A model without it can still post a positive ROI for a season, and that
ROI means nothing.

The measurement, stated plainly: for every outcome, compare what the model
thought against what the line did between open and close. If the model is
finding genuine mispricing, the outcomes it likes should drift toward it.

**Like-for-like within one book, always.** The drift comes from the benchmark
book's own open and close, so the edge it is compared against must be measured
against that same book's opening price — not against the cross-book consensus.
Mixing them measures the gap between two books as if it were market movement,
which is the same error the odds_quotes provider index exists to prevent.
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
    _value,
    reported_blind_columns,
)
from better_bettor.features import MARKETS, MATCH_ODDS, FeatureRow, build_features
from better_bettor.odds import probability_points
from better_bettor.paper import corrected_z, family_size_for
from better_bettor.registry import load_registry
from better_bettor.storage import db

# A model edge below this is inside its own error bars, so the "picks" subset
# uses the same bar the betting simulation does.
DEFAULT_EDGE_THRESHOLD = 0.02

# Below this spread, a series is constant and its correlation is undefined.
# Probabilities live in [0, 1], so 1e-12 is far below any real variation and far
# above the float noise of a repeated value.
STD_TOLERANCE = 1e-12


@dataclass(frozen=True)
class BlindTraining:
    """Outcomes scored by a fold whose training window carried no price column.

    An absent column is not a weak one: sklearn's imputer drops it, so the
    fold's model predicts off whatever is left while appearing to use a price.
    `backtest` prints this; `clv` did not, and `clv` is what Section 19 grades
    a promotion on.

    Zero outcomes is a measurement, not a default - every field defaults to the
    "nothing was blind" case so an old report reads as clean only when it is.
    """

    outcomes: int = 0
    columns: tuple[str, ...] = ()

    @property
    def any(self) -> bool:
        return self.outcomes > 0


@dataclass(frozen=True)
class ClvReport:
    league_key: str
    market_key: str
    observations: int
    picks: int
    # Correlation between (model probability - benchmark opening probability)
    # and the benchmark's own open->close drift.
    correlation: float | None
    # Mean drift on the outcomes the model would have backed, as a
    # PROBABILITY - 0.00040 here is 0.040 probability points. This comment used
    # to say "in probability points" and the renderer believed it, printing the
    # raw number under that label and overstating the unit by 100x on Section
    # 19's primary criterion. `odds.probability_points` does the conversion at
    # every render site; the stored value stays a probability so it can be
    # compared to the vig without either side being scaled first.
    mean_drift_on_picks: float | None
    # Share of picks the line moved toward at all. A mean can be carried by a
    # few large moves; this says whether it is broad.
    beat_rate: float | None
    drift_sd: float | None
    # The benchmark book's margin on the fixtures we picked, expressed per
    # outcome. This is the bar the drift has to clear: a line that moves toward
    # us by less than the margin we paid to enter is a real signal that still
    # loses money, and "the interval excludes zero" says nothing about which.
    vig_per_outcome: float | None = None
    #: How much of this measurement came from a model that never saw a price.
    blind: BlindTraining = BlindTraining()

    @property
    def drift_covers_the_vig(self) -> bool | None:
        """None when either side is unmeasured — never False, which would read
        as a measured failure rather than an absent measurement."""
        if self.mean_drift_on_picks is None or self.vig_per_outcome is None:
            return None
        return self.mean_drift_on_picks > self.vig_per_outcome

    @property
    def measurable(self) -> bool:
        return self.correlation is not None

    def interval(self, family_size: int = 1) -> tuple[float, float] | None:
        """Interval on the mean drift, corrected for the search that found it."""
        if self.mean_drift_on_picks is None or self.picks < 2 or not self.drift_sd:
            return None
        margin = corrected_z(family_size) * self.drift_sd / np.sqrt(self.picks)
        return self.mean_drift_on_picks - margin, self.mean_drift_on_picks + margin


def measure(
    edges: list[float], drifts: list[float], *, edge_threshold: float = DEFAULT_EDGE_THRESHOLD
) -> tuple[float | None, float | None, float | None, float | None, int]:
    """Correlation, mean drift on picks, beat rate, drift sd, pick count.

    Pure, so the arithmetic is testable without a database or a fitted model.
    Returns None rather than 0.0 when there is nothing to measure — a
    correlation that could not be computed is not a correlation of zero, and
    zero is a meaningful value here (it is the finding).
    """
    if len(edges) < 2 or len(edges) != len(drifts):
        return None, None, None, None, 0
    e, d = np.asarray(edges, float), np.asarray(drifts, float)
    # A constant series has no correlation defined; numpy would return nan and
    # a nan compared against a threshold is silently False. Against a TOLERANCE
    # rather than against zero, because a series of repeated floats has a std of
    # ~1e-17 rather than exactly 0 - enough to pass a `> 0` guard and come back
    # with a correlation of 7e-17, which is noise wearing a number's face.
    constant = e.std() < STD_TOLERANCE or d.std() < STD_TOLERANCE
    correlation = None if constant else float(np.corrcoef(e, d)[0, 1])
    picked = e > edge_threshold
    if not picked.any():
        return correlation, None, None, None, 0
    chosen = d[picked]
    return (
        correlation,
        float(chosen.mean()),
        float((chosen > 0).mean()),
        float(chosen.std(ddof=1)) if len(chosen) > 1 else None,
        int(picked.sum()),
    )


def collect(
    rows: list[FeatureRow], *, market: str = MATCH_ODDS, folds: int = 4, seed: int = 0
) -> tuple[list[float], list[float], list[float]]:
    """Walk forward, and for every outcome record (model edge, line drift).

    Walk-forward for the same reason the backtest is: a model that has seen the
    fixture cannot be asked what it thought beforehand. The drift is a fact
    about the match that is only known at kickoff, so it is used strictly as an
    outcome to be scored against, never as an input.
    """
    definition = MARKETS[market]
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    names = _feature_names(ordered, False)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in ordered], dtype=float)
    y = np.array([definition.labels.index(r.label) for r in ordered])

    edges: list[float] = []
    drifts: list[float] = []
    vigs: list[float] = []
    # Outcomes scored by a fold whose training window carried no price at all,
    # and which columns were missing. See `blind` below.
    blind_outcomes = 0
    blind_columns: set[str] = set()
    cuts = np.linspace(MIN_TRAIN_ROWS, len(ordered), folds + 1).astype(int)
    for start, end in itertools.pairwise(cuts):
        if end <= start or start < MIN_TRAIN_ROWS:
            continue
        # The archive's RESULTS start in 2005 and its PRICES do not - h2h in
        # 2012, totals in 2019 - so an early fold can train on rows where
        # `consensus_prob_*` has no observed value anywhere. sklearn's imputer
        # then DROPS the column and says so in a warning nobody reads, and the
        # fold's model predicts with no price while its edges are pooled into
        # the interval the gate promotes on. `backtest` was taught to report
        # exactly this and `clv` was not - and `clv` is Section 19's PRIMARY
        # criterion. Measured 2026-08-27: h2h 0 of 4 folds, totals **3 of 4 on
        # every league**, carrying 25-35% of each league's scored outcomes.
        blind = [
            n
            for j, n in enumerate(names)
            if n.startswith("consensus_prob_") and bool(np.isnan(x[:start, j]).all())
        ]
        before = len(edges)
        # The raw sklearn warning is silenced HERE and not globally: this is
        # the line that produces it, and the `blind` list above is the report
        # that replaces it. See `backtest.reported_blind_columns`.
        with reported_blind_columns():
            model = _fit(x[:start], y[:start], seed=seed)
            # Inside the guard as well: SimpleImputer warns again from
            # `transform`, so wrapping only the fit silences half of them.
            predicted = model.predict_proba(x[start:end])
        for row, probs in zip(ordered[start:end], predicted, strict=True):
            for i, name in enumerate(definition.outcomes):
                key = name.lower()
                # The benchmark book's OWN opening price, so the edge and the
                # drift describe the same book.
                opening = row.features.get(f"market_prob_{key}")
                drift = row.features.get(f"drift_{key}_open_to_close")
                if opening is None or drift is None:
                    continue
                edges.append(float(probs[i]) - float(opening))
                drifts.append(float(drift))
                overround = row.features.get("market_overround_open")
                vigs.append(
                    float("nan") if overround is None
                    else float(overround) / len(definition.outcomes)
                )
        if blind:
            blind_outcomes += len(edges) - before
            blind_columns.update(blind)
    return edges, drifts, vigs, BlindTraining(blind_outcomes, tuple(sorted(blind_columns)))


def report_for(
    rows: list[FeatureRow],
    *,
    league_key: str,
    market: str = MATCH_ODDS,
    folds: int = 4,
    edge_threshold: float = DEFAULT_EDGE_THRESHOLD,
) -> ClvReport:
    edges, drifts, vigs, blind = collect(rows, market=market, folds=folds)
    correlation, mean_drift, beat_rate, drift_sd, picks = measure(
        edges, drifts, edge_threshold=edge_threshold
    )
    picked_vig = [
        v
        for e, v in zip(edges, vigs, strict=True)
        if e > edge_threshold and not math.isnan(v)
    ]
    vig = sum(picked_vig) / len(picked_vig) if picked_vig else None
    return ClvReport(
        league_key=league_key,
        market_key=market,
        observations=len(edges),
        picks=picks,
        correlation=correlation,
        mean_drift_on_picks=mean_drift,
        beat_rate=beat_rate,
        drift_sd=drift_sd,
        vig_per_outcome=vig,
        blind=blind,
    )


def blind_note(report: ClvReport) -> list[str]:
    """The paragraph `backtest` prints and `clv` did not.

    Empty when nothing was blind, so a clean run says nothing rather than
    saying "0 outcomes came from a blind model", which reads as a caveat.
    """
    if not report.blind.any:
        return []
    share = report.blind.outcomes / report.observations if report.observations else 0.0
    columns = ", ".join(report.blind.columns)
    return [
        "",
        (
            f"  {report.blind.outcomes} of {report.observations} outcome(s) "
            f"({share:.0%}) were scored by a fold whose"
        ),
        f"  training window had no observed value for {columns}.",
        "  An absent column is not a weak one - sklearn drops it, so those",
        "  edges come from a model that never saw a price. This is Section 19's",
        "  PRIMARY criterion, so it is stated rather than left in a warning.",
    ]


def render(report: ClvReport, *, family_size: int = 1) -> str:
    lines = [
        f"Closing-line value - {report.league_key}, {report.market_key}",
        "",
        f"  outcomes measured   {report.observations}",
    ]
    if not report.measurable:
        # Section 4: not measurable is reported as not measurable. Section 19 is
        # explicit that "CLV unavailable" is never "CLV passed".
        lines += [
            "",
            "  CLV not measurable - the benchmark book did not publish both an",
            "  opening and a closing price for enough outcomes. Section 19 then",
            "  requires a STRICTER substitute bar, never a waived criterion.",
        ]
        return "\n".join(lines + blind_note(report))

    lines += [
        f"  model edge vs line  correlation {report.correlation:+.4f}",
        f"  picks (edge > 2%)   {report.picks}",
    ]
    if report.mean_drift_on_picks is None:
        lines.append("  no outcome cleared the edge threshold - nothing to grade")
        return "\n".join(lines + blind_note(report))

    lines += [
        # `probability_points`, not a raw float under the words "probability
        # points". The drift is a difference between two probabilities, so
        # +0.00040 is 0.040 POINTS and the line was stating its unit wrong by a
        # factor of 100 - on Section 19's primary criterion. CLAUDE.md's prose
        # has always had it right ("the line really does move toward these
        # picks, by 0.1 to 0.25 probability points"), which is what made the
        # output findable: the numbers in its tables are raw probabilities and
        # the sentences around them are points.
        f"  mean drift on picks {probability_points(report.mean_drift_on_picks, places=3)}",
        f"  line moved to us    {report.beat_rate:.1%} of picks",
    ]
    bounds = report.interval(family_size)
    if bounds is not None:
        low, high = bounds
        verdict = (
            "excludes zero" if low > 0 or high < 0
            else "includes zero - no closing-line value"
        )
        # Same units as the drift it bounds, and as the vig it is weighed
        # against. The panel's closing sentence compares all three, and two of
        # them in probability beside one in points cannot be compared at all.
        lines.append(
            f"  95% CI              [{probability_points(low, places=3)}, "
            f"{probability_points(high, places=3)}]  - {verdict}"
        )
        if family_size > 1:
            lines.append(f"                      (corrected for {family_size} searched)")
        else:
            # Never silent. `backtest` printed this and `clv` did not, so an
            # uncorrected CLV interval was indistinguishable from a corrected
            # one - on the criterion Section 19 weighs above ROI.
            lines += [
                "                      UNCORRECTED: one test among however many",
                "                      combinations were searched.",
            ]
    # The bar, printed next to the number that has to clear it. An interval
    # excluding zero says the drift is real; it says nothing about whether the
    # drift is bigger than the margin paid to enter, and only the second of
    # those makes money.
    covers = report.drift_covers_the_vig
    if covers is None:
        lines.append(
            "  vig on those picks  not measured - the drift cannot be compared"
            " to its cost"
        )
    else:
        verdict = "clears it" if covers else "does NOT clear it"
        lines.append(
            f"  vig on those picks  "
            f"{probability_points(report.vig_per_outcome, places=3)} per outcome"
            f" - the drift {verdict}"
        )
    lines += [
        "",
        "  A coin flip beats the line 50% of the time. What matters is whether",
        "  the drift is large enough to pay for the spread it was taken across.",
    ]
    return "\n".join(lines + blind_note(report))



def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Measure closing-line value.")
    parser.add_argument("league")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument("--folds", type=int, default=4)
    parser.add_argument(
        "--family-size",
        type=int,
        # The search space, not 1. CLV is Section 19's PRIMARY criterion and
        # this defaulted to no correction - more quietly than `backtest`, which
        # at least printed a note asking for a re-run. The three leagues whose
        # CLV intervals exclude zero are the finding that table hangs on, and a
        # bare `clv <league>` reported them uncorrected with nothing saying so.
        #
        # `gate` was always right here: it passes its own `family_size_for`.
        default=family_size_for(load_registry()),
        help=(
            "how many league/market combinations were searched. Defaults to "
            "the whole search space; the gate uses the same number"
        ),
    )
    args = parser.parse_args(argv)

    with db.connect() as conn:
        matches, odds = db.load_training_matches(conn, args.league, market_key=args.market)
    if not matches:
        print(f"No historical matches for {args.league!r}. Run backfill first.")
        return 1
    rows = build_features(matches, odds, market=args.market)
    report = report_for(rows, league_key=args.league, market=args.market, folds=args.folds)
    print(render(report, family_size=args.family_size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
