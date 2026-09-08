"""The Section 19 promotion gate: Phase B -> C, and back again.

    uv run python -m better_bettor.gate epl
    uv run python -m better_bettor.gate epl --apply

This is the only place in the system where a market becomes handoff-eligible,
and it is deliberately hard to pass. Section 19's list, in order:

- **CLV where it is measurable**, and a STRICTER substitute bar where it is not.
  Never "CLV unavailable" read as "CLV passed".
- **Unit ROI with a confidence interval excluding zero** - corrected for the
  number of league/market combinations actually searched, which the gate counts
  for itself rather than accepting as an argument.
- **A minimum sample, counted correlation-aware.** 500 bets across 20 matches is
  not 500 observations, so a minimum number of distinct EVENTS is required
  alongside the bet count.
- **Drawdown**, because a positive mean with wild variance is not an edge worth
  handing money to.

And it runs in both directions. A market that cleared the gate in March can stop
having an edge in June; without demotion a one-time pass becomes a permanent
licence, which is the most dangerous state the system could be in, because it is
one it could never leave on its own.

Passing the gate still does not place a bet. Section 2 requires a separate,
logged, per-market manual arm step after this, and this module has no way to
perform one.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from better_bettor import clv
from better_bettor.features import MARKETS, build_features
from better_bettor.paper import FAMILY_ALPHA, Phase, Result, corrected_z
from better_bettor.registry import Registry, load_registry
from better_bettor.storage import db

# --------------------------------------------------------------------------
# Every threshold, in one place (Section 19's last bullet)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GateCriteria:
    """One tunable object rather than magic numbers scattered through the code.

    The `unmeasurable_*` fields are the Section 19 substitute bar for markets
    with no closing line. They are STRICTER than the ones they replace, not
    equal to them and not absent: a market that cannot produce the primary
    evidence has to produce more of the secondary evidence instead.
    """

    # Sample. Bets first, then distinct events, because the second is the one
    # that makes the first mean something.
    min_settled_bets: int = 400
    min_distinct_events: int = 150

    # CLV. Both bars: the drift must be significantly positive AND large enough
    # to pay the spread it was taken across. Three of nine leagues cleared the
    # first and none cleared the second, which is exactly why both are here.
    min_clv_beat_rate: float = 0.50

    # Drawdown, as a fraction of the peak the running P&L reached.
    max_drawdown: float = 0.35

    # The substitute bar where CLV is not measurable.
    unmeasurable_min_settled_bets: int = 1000
    unmeasurable_min_distinct_events: int = 400
    unmeasurable_family_alpha: float = 0.01


DEFAULT_GATE_CRITERIA = GateCriteria()


# --------------------------------------------------------------------------
# One criterion, and the three states it can be in
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Criterion:
    """`met` is a tri-state on purpose.

    True passed, False failed, None could not be measured. None is NOT False:
    both block promotion, but they call for different actions - a failure means
    the market has no edge, while an absent measurement means the gate does not
    yet know, and reporting the second as the first sends someone looking for a
    problem in the model instead of in the data.
    """

    name: str
    met: bool | None
    detail: str

    @property
    def blocking(self) -> bool:
        return self.met is not True


@dataclass(frozen=True)
class GateAssessment:
    league_key: str
    market_key: str
    clv_measurable: bool
    family_size: int
    criteria: tuple[Criterion, ...]

    @property
    def passed(self) -> bool:
        """Every criterion met. An unmeasured one blocks, so a market with no
        data cannot pass by having nothing to fail."""
        return bool(self.criteria) and not any(c.blocking for c in self.criteria)

    @property
    def blockers(self) -> tuple[Criterion, ...]:
        return tuple(c for c in self.criteria if c.blocking)

    @property
    def reason(self) -> str:
        if self.passed:
            return "cleared the Section 19 gate: " + "; ".join(
                c.detail for c in self.criteria
            )
        return "held below Section 19: " + "; ".join(c.detail for c in self.blockers)


# --------------------------------------------------------------------------
# The measurements
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BetLedger:
    """The staked, settled subset of the prediction log, reduced to what the
    gate needs. Separate from the assessment so the arithmetic is testable
    without a database."""

    bets: int
    distinct_events: int
    staked: float
    profit: float
    profit_sq: float
    max_drawdown: float | None

    @property
    def roi(self) -> float | None:
        return self.profit / self.staked if self.staked > 0 else None

    def roi_interval(
        self, family_size: int, *, family_alpha: float = FAMILY_ALPHA
    ) -> tuple[float, float] | None:
        """Interval on profit per unit staked, from the PER-BET spread.

        Per-bet, never from the aggregate return: a winner at 4.0 returns +3 and
        a loser returns -1, and an interval computed from the total hides that
        spread entirely. Computing it the wrong way once reported an EPL
        interval of [-0.20%, -0.03%] - narrow, excluding zero, and meaningless.
        """
        if self.bets < 2 or self.staked <= 0:
            return None
        mean = self.profit / self.bets
        variance = max((self.profit_sq - self.bets * mean**2) / (self.bets - 1), 0.0)
        margin = corrected_z(family_size, family_alpha=family_alpha) * math.sqrt(
            variance / self.bets
        )
        # Expressed per unit STAKED so it is comparable with `roi`, rather than
        # per bet, which would be a different denominator wearing the same name.
        scale = self.bets / self.staked
        return (mean - margin) * scale, (mean + margin) * scale


def ledger_from(rows: list[dict]) -> BetLedger:
    """Reduce settled predictions to the gate's inputs.

    Zero-stake Phase A rows are excluded: they carry no money, and counting them
    would inflate the sample with observations that could not have won or lost
    anything. Voids are excluded for the same reason - a returned stake is not a
    resolved wager, and Section 12 keeps it as a distinct settlement state
    precisely so it does not get averaged into one.
    """
    staked = [
        row
        for row in rows
        if float(row["stake"]) > 0 and row["result"] != Result.VOID.value
    ]
    total_staked = sum(float(row["stake"]) for row in staked)
    profits = [float(row["returned"]) - float(row["stake"]) for row in staked]

    return BetLedger(
        bets=len(staked),
        distinct_events=len({row["event_key"] for row in staked}),
        staked=total_staked,
        profit=sum(profits),
        profit_sq=sum(p * p for p in profits),
        max_drawdown=_max_drawdown(profits),
    )


def _max_drawdown(profits: list[float]) -> float | None:
    """Deepest peak-to-trough fall of the running P&L, as a fraction of the peak.

    None when the curve never rose above where it started: there is no peak to
    fall from, and calling that a drawdown of 0.0 would report the worst
    possible equity curve as the safest one.
    """
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for p in profits:
        equity += p
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak)
    return worst if peak > 0 else None


# --------------------------------------------------------------------------
# The gate
# --------------------------------------------------------------------------


def assess(
    ledger: BetLedger,
    *,
    league_key: str,
    market_key: str,
    clv_measurable: bool,
    family_size: int,
    clv_beat_rate: float | None = None,
    clv_interval: tuple[float, float] | None = None,
    clv_covers_vig: bool | None = None,
    criteria: GateCriteria = DEFAULT_GATE_CRITERIA,
) -> GateAssessment:
    """Grade one market/league against Section 19. Pure - no database.

    The CLV inputs are passed in rather than measured here, because the gate is
    graded against a live paper ledger while CLV comes from the historical
    archive. Those are different sample periods, and pretending otherwise by
    computing both from one source would be the more convenient lie.
    """
    min_bets = (
        criteria.min_settled_bets
        if clv_measurable
        else criteria.unmeasurable_min_settled_bets
    )
    min_events = (
        criteria.min_distinct_events
        if clv_measurable
        else criteria.unmeasurable_min_distinct_events
    )
    alpha = FAMILY_ALPHA if clv_measurable else criteria.unmeasurable_family_alpha

    checks = [
        _sample_criterion(ledger.bets, min_bets, "settled bets"),
        _sample_criterion(ledger.distinct_events, min_events, "distinct events"),
        _roi_criterion(ledger, family_size, alpha),
        _drawdown_criterion(ledger.max_drawdown, criteria.max_drawdown),
    ]
    if clv_measurable:
        checks += _clv_criteria(clv_beat_rate, clv_interval, clv_covers_vig, criteria)
    else:
        checks.append(
            Criterion(
                "clv",
                True,
                f"CLV not measurable for {market_key!r}; the stricter substitute "
                f"bar applies instead ({min_bets} bets, {min_events} events, "
                f"alpha {alpha})",
            )
        )

    return GateAssessment(
        league_key=league_key,
        market_key=market_key,
        clv_measurable=clv_measurable,
        family_size=family_size,
        criteria=tuple(checks),
    )


def _sample_criterion(actual: int, required: int, label: str) -> Criterion:
    return Criterion(
        "min_" + label.replace(" ", "_"),
        actual >= required,
        f"{actual}/{required} {label}",
    )


def _roi_criterion(ledger: BetLedger, family_size: int, alpha: float) -> Criterion:
    bounds = ledger.roi_interval(family_size, family_alpha=alpha)
    if bounds is None or ledger.roi is None:
        return Criterion("roi", None, "ROI not measurable - no settled stake")
    low, high = bounds
    detail = (
        f"ROI {ledger.roi:+.2%}, {1 - alpha:.0%} CI [{low:+.2%}, {high:+.2%}] "
        f"corrected for {family_size} searched"
    )
    if low > 0:
        return Criterion("roi", True, detail + " - excludes zero, positive")
    if high < 0:
        return Criterion("roi", False, detail + " - excludes zero, NEGATIVE")
    return Criterion("roi", False, detail + " - includes zero")


def _drawdown_criterion(actual: float | None, limit: float) -> Criterion:
    if actual is None:
        # The equity curve never rose above where it started. That is not a
        # measured drawdown of zero - it is a curve with no peak to fall from,
        # and it is the shape a losing market has.
        return Criterion(
            "drawdown",
            None,
            "drawdown not measurable - the P&L never rose above its start",
        )
    return Criterion(
        "drawdown", actual <= limit, f"max drawdown {actual:.1%} (limit {limit:.0%})"
    )


def _clv_criteria(
    beat_rate: float | None,
    interval: tuple[float, float] | None,
    covers_vig: bool | None,
    criteria: GateCriteria,
) -> list[Criterion]:
    if interval is None:
        return [
            Criterion(
                "clv",
                None,
                "CLV is measurable for this market but has not been measured - "
                "run `clv` for it. Section 19: never treat an unmeasured CLV as "
                "a passed one",
            )
        ]
    low, high = interval
    significant = Criterion(
        "clv_significant",
        low > 0,
        f"CLV drift CI [{low:+.5f}, {high:+.5f}]"
        + (
            " - excludes zero, positive"
            if low > 0
            else " - not significantly positive"
        ),
    )
    rate = Criterion(
        "clv_beat_rate",
        None if beat_rate is None else beat_rate > criteria.min_clv_beat_rate,
        "beat rate not measured"
        if beat_rate is None
        else f"line moved to us on {beat_rate:.1%} of picks "
        f"(needs > {criteria.min_clv_beat_rate:.0%})",
    )
    # The bar all three CLV-positive leagues failed. A drift that is real and
    # smaller than the spread it was taken across is a losing bet, and an
    # interval excluding zero says nothing about which of the two it is.
    #
    # The wording tracks `significant`, because it was written for the leagues
    # where the drift IS established and read as a contradiction everywhere
    # else: EPL printed "not significantly positive" and "the drift is REAL"
    # two lines apart, about one measurement. A reader could take the second
    # for a finding, which is the exact false positive this gate exists to
    # refuse. Both spellings still FAIL - only the claim about why changes.
    if covers_vig is None:
        vig_reason = "whether the drift covers the vig was not measured"
    elif covers_vig:
        vig_reason = "the drift covers the vig it was taken across"
    elif low > 0:
        vig_reason = (
            "the drift is REAL and smaller than the vig - a signal that still "
            "loses money"
        )
    else:
        vig_reason = (
            "the drift does not cover the vig, and is not established as a "
            "drift at all - its interval includes zero"
        )
    vig = Criterion("clv_covers_vig", covers_vig, vig_reason)
    return [significant, rate, vig]


# --------------------------------------------------------------------------
# Family size, counted rather than remembered
# --------------------------------------------------------------------------


def clv_inputs_for(
    conn, league_key: str, market_key: str, *, family_size: int
) -> tuple[float | None, tuple[float, float] | None, bool | None, str]:
    """Measure CLV from the archive, for the gate to grade.

    Returns `(beat_rate, interval, covers_vig, provenance)`. All three numbers
    are None when there is nothing to measure, which the gate treats as a block
    rather than a pass.

    **The provenance string is not decoration.** This measurement comes from the
    historical archive while every other criterion comes from the live paper
    ledger, and those are different sample periods. Reporting them side by side
    without saying so would imply one window that does not exist. Section 19
    wants CLV; it does not want CLV quietly relabelled as something it is not.
    """
    matches, odds = db.load_training_matches(conn, league_key, market_key=market_key)
    if not matches:
        return None, None, None, "no archive for this league"

    rows = build_features(matches, odds, market=market_key)
    report = clv.report_for(rows, league_key=league_key, market=market_key)
    window = (
        f"archive, {report.observations} outcomes over {len(matches)} matches, "
        f"walk-forward"
    )
    if report.blind.any:
        # The provenance string is the gate's one chance to qualify a number it
        # is about to promote on. `clv` pools edges from folds whose training
        # window carried no price column - 3 of 4 folds on totals in every
        # league, 25-35% of the scored outcomes - and until this line the gate
        # printed the total with no hint that a third of it came from a model
        # that never saw a price.
        window += (
            f"; {report.blind.outcomes} of them from folds trained without "
            f"{', '.join(report.blind.columns)}"
        )
    return (
        report.beat_rate,
        report.interval(family_size),
        report.drift_covers_the_vig,
        window,
    )


def family_size_for(registry: Registry) -> int:
    """How many league/market combinations this system could promote.

    Counted from the SEARCH SPACE - every registered league times every market
    the pipeline models - rather than from a flag or from a log of what happened
    to have been run. That distinction is the point. `backtest --family-size N`
    is a number a human has to remember, and the single run where it is
    forgotten is the run that promotes noise; a count taken from a log of
    completed runs has the same flaw more quietly, because a search that was
    tried and abandoned is still a search that made the survivor less
    surprising.

    It also means adding a tenth league widens every existing interval, which is
    correct: one more league is one more chance for noise to clear the bar.
    """
    return max(len(registry.leagues) * len(MARKETS), 1)


# --------------------------------------------------------------------------
# Both directions (Section 19: demotion, not just promotion)
# --------------------------------------------------------------------------


def apply(conn, assessment: GateAssessment, current: Phase) -> str | None:
    """Promote B -> C on a pass, demote C -> B on a fail. Returns what was
    recorded, or None when the phase is already right.

    Demotion is not optional and not manual. A market that cleared the gate and
    stopped clearing it must lose handoff-eligible status by itself, because the
    alternative is a system whose most dangerous state is the one state it
    cannot leave.

    A market still in Phase A is untouched in either direction: Section 11's
    A -> B step is graded on calibration, which this gate does not measure, and
    jumping a market straight to C would skip it.
    """
    if assessment.passed and current is Phase.PAPER:
        return _record(conn, assessment, Phase.HANDOFF, assessment.reason)
    if not assessment.passed and current is Phase.HANDOFF:
        return _record(
            conn,
            assessment,
            Phase.PAPER,
            "DEMOTED from Phase C - " + assessment.reason,
        )
    return None


def _record(conn, assessment: GateAssessment, phase: Phase, reason: str) -> str:
    db.record_phase(
        conn,
        league_key=assessment.league_key,
        market_key=assessment.market_key,
        phase=phase.value,
        reason=reason,
    )
    conn.commit()
    return reason


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

_MARK = {True: "PASS", False: "FAIL", None: " ?? "}


def render(
    assessment: GateAssessment,
    *,
    phase: Phase | None = None,
    clv_window: str | None = None,
    ledger_window: str | None = None,
) -> str:
    measurable = (
        "yes" if assessment.clv_measurable else "no - the stricter bar applies"
    )
    searched = f"{assessment.family_size} league/market combinations searched"
    lines = [
        f"Section 19 promotion gate - {assessment.league_key}, {assessment.market_key}",
        "",
        f"  currently           phase {phase.value if phase else 'unknown'}",
        f"  CLV measurable      {measurable}",
        f"  family size         {searched}",
    ]
    # Two windows, named. The CLV criteria are graded on the historical archive
    # and everything else on the live paper ledger; printing them in one block
    # without saying so would imply a single sample period that does not exist.
    if clv_window or ledger_window:
        lines += [
            f"  CLV measured on     {clv_window or 'not measured'}",
            f"  everything else on  {ledger_window or 'the live paper ledger'}",
        ]
    lines.append("")
    lines += [
        f"  [{_MARK[c.met]}] {c.name:<18} {c.detail}" for c in assessment.criteria
    ]
    lines += ["", f"  VERDICT: {'PASS' if assessment.passed else 'HELD'}"]
    if assessment.passed:
        lines += [
            "",
            "  Passing this gate does NOT place a bet. Section 2 requires an",
            "  explicit, logged, per-market manual arm step before any real",
            "  money moves, and nothing here can perform one.",
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Section 19 promotion gate.")
    parser.add_argument("league")
    parser.add_argument(
        "--market",
        action="append",
        help="repeatable. Default: every modelled market in the league.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="record the promotion or demotion, rather than only reporting it",
    )
    parser.add_argument("--clv-low", type=float, help="CLV drift interval lower bound")
    parser.add_argument("--clv-high", type=float, help="CLV drift interval upper bound")
    parser.add_argument("--clv-beat-rate", type=float)
    parser.add_argument(
        "--clv-covers-vig",
        action=argparse.BooleanOptionalAction,
        help="whether the measured drift exceeds the vig on the same picks",
    )
    parser.add_argument(
        "--skip-clv",
        action="store_true",
        help="do not measure CLV (it trains models and takes ~a minute). The "
        "gate then reports it as unmeasured, which BLOCKS - it is not a waiver",
    )
    args = parser.parse_args(argv)

    registry = load_registry()
    league = registry.league(args.league)
    family_size = family_size_for(registry)
    # Every market the pipeline models for this league, unless one was named.
    # Section 23 item 7 asks for the metrics visible per market, and reporting
    # one market per invocation makes the other markets a thing you have to
    # remember to go and look at.
    market_keys = args.market or [m.key for m in league.markets if m.key in MARKETS]
    if not market_keys:
        print(f"{args.league} has no modelled market to gate.")
        return 1

    exit_code = 0
    with db.connect() as conn:
        for index, market_key in enumerate(market_keys):
            if index:
                print()
            exit_code |= _gate_one(
                conn, args, league, market_key, family_size=family_size
            )
    return exit_code


def _gate_one(conn, args, league, market_key: str, *, family_size: int) -> int:
    spec = league.market(market_key)
    current = db.current_phase(conn, league.key, market_key)
    if current is None:
        print(
            f"{league.key}/{market_key} has never been observed - there is "
            "nothing to gate. Run predict and settle first."
        )
        return 1
    phase = Phase(current[0])

    beat_rate, interval, covers_vig = (
        args.clv_beat_rate,
        (args.clv_low, args.clv_high)
        if args.clv_low is not None and args.clv_high is not None
        else None,
        args.clv_covers_vig,
    )
    window = "supplied on the command line" if interval else None
    # Measure it rather than asking for it. The flags stay as an override,
    # because a number measured elsewhere is sometimes the one you want to
    # grade against - but the default must not be "whatever was typed".
    if interval is None and not args.skip_clv and spec.clv_measurable:
        beat_rate, interval, covers_vig, window = clv_inputs_for(
            conn, league.key, market_key, family_size=family_size
        )

    assessment = assess(
        ledger_from(db.settled_predictions(conn, league.key, market_key)),
        league_key=league.key,
        market_key=market_key,
        clv_measurable=spec.clv_measurable,
        family_size=family_size,
        clv_beat_rate=beat_rate,
        clv_interval=interval,
        clv_covers_vig=covers_vig,
    )
    print(render(assessment, phase=phase, clv_window=window))
    if args.apply:
        recorded = apply(conn, assessment, phase)
        print()
        print(f"  recorded: {recorded}" if recorded else "  no phase change")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# --------------------------------------------------------------------------
# Section 23 item 7: the four metrics computed and visible PER MARKET, in one
# view rather than one invocation each.
# --------------------------------------------------------------------------


def _criterion(assessment: GateAssessment, *names: str) -> Criterion | None:
    """The first of `names` present on the assessment.

    Several names, because CLV arrives under different ones depending on how
    much is known: `clv_significant` once an interval exists, plain `clv` when
    it has not been measured or is not measurable for the market. Looking for
    only the first renders an unmeasured CLV as an *absent* one, and those are
    different claims - absent says the gate does not check it, unmeasured says
    the gate checks it and is still waiting.
    """
    by_name = {c.name: c for c in assessment.criteria}
    return next((by_name[n] for n in names if n in by_name), None)


# One character each, so a metric and its verdict fit one cell without the
# word PASS appearing twice on a row meaning two different things.
_CELL_MARK = {True: "+", False: "x", None: "?"}


def _cell(criterion: Criterion | None, width: int) -> str:
    """One metric as a mark plus its number, clipped to `width`.

    `.` means the criterion was not part of this assessment at all; `?` means it
    was and could not be measured. Collapsing those two would merge "not checked
    here" with "unknown", and only the second is a reason to go and run
    something.
    """
    if criterion is None:
        return ".".rjust(width)
    text = f"{_CELL_MARK[criterion.met]} {_short(criterion)}"
    return text[: width - 1].rjust(width)


def _short(criterion: Criterion) -> str:
    """The number out of the criterion's sentence, for a table cell.

    Deliberately crude - the full sentence lives in `render`, and this view is
    an index into it rather than a replacement. What it must never do is turn an
    unmeasured criterion into a plausible-looking figure, which is why None
    short-circuits before any parsing.
    """
    if criterion.met is None:
        return "n/a"
    for token in criterion.detail.replace("/", " ").split():
        if any(ch.isdigit() for ch in token):
            return token.strip("[],;")
    return "ok" if criterion.met else "no"


SUMMARY_HELP = (
    "The four Section 19 metrics per market. `+` met, `x` failed, `?` NOT\n"
    "  measured - and `?` blocks exactly as `x` does, because an absent\n"
    "  measurement is not a passing one."
)


def summary_panel(
    assessments: list[GateAssessment],
    *,
    phases: dict[tuple[str, str], Phase] | None = None,
    clv_measured: bool = True,
) -> str:
    """One row per market: sample size, ROI interval, drawdown, CLV, verdict.

    Composed from the same `GateAssessment` the single-market report renders, so
    this view can never disagree with the gate that promotes on it - which is
    the rule the dashboard already follows for ROI.
    """
    lines = [
        "PROMOTION GATE (Section 19)",
        "",
        f"  {SUMMARY_HELP}",
    ]
    if not clv_measured:
        # Said plainly, because a CLV column of `??` with no explanation reads
        # as a data problem rather than as a measurement this view declined to
        # spend a minute per market on.
        lines += [
            "",
            "  CLV is NOT measured in this view - it retrains per market and costs",
            "  about a minute each. Every verdict here is therefore at most as",
            "  permissive as the real gate, never more. Run `gate <league>` for it.",
        ]
    if not assessments:
        return "\n".join(lines + ["", "  No market has been observed yet."])
    header = (
        f"  {'market':<22}{'phase':>6}{'bets':>9}{'ROI CI':>10}"
        f"{'drawdn':>9}{'CLV':>10}{'verdict':>10}"
    )
    lines += ["", header]
    for a in assessments:
        phase = (phases or {}).get((a.league_key, a.market_key))
        lines.append(
            f"  {a.league_key + '/' + a.market_key:<22}"
            f"{(phase.value if phase else '?'):>6}"
            f"{_cell(_criterion(a, 'min_settled_bets'), 9)}"
            f"{_cell(_criterion(a, 'roi'), 10)}"
            f"{_cell(_criterion(a, 'drawdown'), 9)}"
            f"{_cell(_criterion(a, 'clv_significant', 'clv'), 10)}"
            f"{('PASS' if a.passed else 'HELD'):>10}"
        )
    return "\n".join(lines)
