"""Paper-trading engine: staking, settlement, bankroll, Phase A exit (Sections 11-13).

Pure functions over plain values, deliberately. Every rule here is one that gets
a real number wrong if it is subtly off — a stake too large, a void counted as a
loss, a bankroll reset that erases the track record the promotion gate depends
on — and pure functions can be tested exhaustively without a database.

The rules that are easy to state and easy to get wrong:

  - **Kelly is ramped into, never started at.** Kelly sizes by an edge estimate,
    so a model that has just cleared Phase A would stake most aggressively at
    exactly the moment it knows least (Section 12). New markets bet flat.
  - **Correlated exposure is capped per event, not per bet.** Match winner,
    totals and player props on one game share an underlying result, so Kelly's
    independence assumption over-stakes a correlated set systematically
    (Section 13). Stakes within a group scale down together.
  - **Void is neither a win nor a loss.** It returns the stake and must not
    enter the win rate as either (Section 12).
  - **A depleted paper bankroll is replenished and logged, never a halt.** Paper
    mode optimizes for uninterrupted learning, and the statistics are computed
    from the full bet log across every reset (Section 13).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from better_bettor.features import MARKETS

# Section 13: fractional Kelly, capped as a share of the current bankroll.
# Quarter Kelly is the usual compromise — full Kelly is optimal only if the
# probability estimate is exactly right, and it never is.
DEFAULT_KELLY_FRACTION = 0.25
MAX_STAKE_FRACTION = 0.02

# Section 12's ramp. Below this many settled bets a market stakes flat; above
# the second threshold, full fractional Kelly; between, a linear blend.
FLAT_UNTIL_SETTLED = 50
FULL_KELLY_AFTER_SETTLED = 250
FLAT_STAKE_FRACTION = 0.005

# Section 13: aggregate exposure to one event, across every correlated market on
# it. Deliberately not much larger than the per-bet cap — the point is that ten
# bets on one match are closer to one bet than to ten.
MAX_EVENT_EXPOSURE_FRACTION = 0.05

# Section 13: when the virtual bankroll falls to this share of its starting
# value it is topped back up, and the reset is logged.
BANKROLL_FLOOR_FRACTION = 0.1
DEFAULT_BANKROLL = 1000.0


class Result(StrEnum):
    WON = "won"
    LOST = "lost"
    VOID = "void"


class Phase(StrEnum):
    """Section 11. Phase C is not terminal: a market drops back to B
    automatically if it stops meeting the Section 19 gate."""

    OBSERVE = "A"
    PAPER = "B"
    HANDOFF = "C"


@dataclass(frozen=True)
class Selection:
    """One thing the model wants to back, before sizing."""

    event_key: str
    market_key: str
    outcome_name: str
    probability: float
    price: float  # live decimal odds at decision time

    @property
    def edge(self) -> float:
        """Expected profit per unit staked. Negative means the price is worse
        than the model thinks the outcome is worth."""
        return self.probability * self.price - 1.0


def kelly_fraction(probability: float, price: float) -> float:
    """The Kelly stake as a share of bankroll, before fractional scaling.

    b = price - 1, the profit per unit staked on a winner. A non-positive edge
    returns zero rather than a negative stake: laying the other side is a
    different instrument and is not what this is.
    """
    if not 0.0 < probability < 1.0 or price <= 1.0:
        return 0.0
    b = price - 1.0
    return max((probability * b - (1.0 - probability)) / b, 0.0)


def ramp_weight(settled_bets: int) -> float:
    """How much of fractional Kelly a market has earned (Section 12).

    0.0 is flat stakes, 1.0 is the full fraction. Measured in settled bets
    rather than elapsed time, because what makes Kelly trustworthy is evidence
    that the probabilities are calibrated, and only settled bets are evidence.
    """
    if settled_bets <= FLAT_UNTIL_SETTLED:
        return 0.0
    if settled_bets >= FULL_KELLY_AFTER_SETTLED:
        return 1.0
    return (settled_bets - FLAT_UNTIL_SETTLED) / (
        FULL_KELLY_AFTER_SETTLED - FLAT_UNTIL_SETTLED
    )


def stake_for(
    selection: Selection,
    *,
    bankroll: float,
    settled_bets: int,
    kelly_fraction_of: float = DEFAULT_KELLY_FRACTION,
    max_stake_fraction: float = MAX_STAKE_FRACTION,
) -> float:
    """Stake for one selection, before correlated-exposure scaling.

    Returns 0.0 on a non-positive edge: a bet the model does not think is worth
    making is not made, rather than made small.
    """
    if bankroll <= 0 or selection.edge <= 0:
        return 0.0

    weight = ramp_weight(settled_bets)
    kelly = kelly_fraction(selection.probability, selection.price) * kelly_fraction_of
    fraction = FLAT_STAKE_FRACTION + weight * (kelly - FLAT_STAKE_FRACTION)
    return round(bankroll * min(fraction, max_stake_fraction), 2)


def scale_for_correlation(
    stakes: dict[str, float],
    *,
    bankroll: float,
    max_event_fraction: float = MAX_EVENT_EXPOSURE_FRACTION,
) -> dict[str, float]:
    """Scale a set of stakes on ONE event down to the aggregate cap (Section 13).

    Scaled proportionally rather than truncated, so the relative sizing the
    model asked for survives: which selection it rates as the best value is
    information, and cutting the last bet to zero would discard it.
    """
    total = sum(stakes.values())
    cap = bankroll * max_event_fraction
    if total <= cap or total <= 0:
        return dict(stakes)
    scale = cap / total
    return {key: round(value * scale, 2) for key, value in stakes.items()}


@dataclass(frozen=True)
class Settlement:
    result: Result
    returned: float


def settle(*, stake: float, price: float, won: bool, voided: bool = False) -> Settlement:
    """Settle one simulated bet.

    A void returns the stake and is recorded as neither a win nor a loss. The
    distinction matters: a run of voids counted as pushes at even money would
    quietly flatter the win rate (Section 12).

    A zero-stake Phase A shadow prediction settles through the same path and
    returns zero, which is exactly why it can share this code — the calibration
    and bucketing machinery never has to special-case it.
    """
    if voided:
        return Settlement(result=Result.VOID, returned=stake)
    if won:
        return Settlement(result=Result.WON, returned=stake * price)
    return Settlement(result=Result.LOST, returned=0.0)


def profit_of(settlement: Settlement, stake: float) -> float:
    """Realised profit. A void is exactly zero, never a rounding artefact."""
    if settlement.result is Result.VOID:
        return 0.0
    return settlement.returned - stake


def needs_reset(
    balance: float,
    *,
    starting: float = DEFAULT_BANKROLL,
    floor: float = BANKROLL_FLOOR_FRACTION,
) -> bool:
    """Section 13: a depleted paper bankroll is topped up and logged, not halted.
    Pausing would throw away the losing streak, which is the training signal."""
    return balance <= starting * floor


# --------------------------------------------------------------------------
# Phase A exit (Section 11)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PhaseCriteria:
    """Per market/league, never global. A headline market clears these in weeks;
    a niche in-play prop on a low-volume league may take far longer, and one
    shared timetable would either stall the first or promote the second on
    nothing."""

    min_days: int = 14
    min_resolved: int = 200
    # Section 11 requires the stated probabilities to be tracking real outcomes,
    # not merely that time has passed.
    max_calibration_error: float = 0.05


# Frozen, so one shared instance is safe as a default and the thresholds stay
# visible in one place rather than repeated at each call site.
DEFAULT_PHASE_CRITERIA = PhaseCriteria()


@dataclass(frozen=True)
class PhaseAssessment:
    phase: Phase
    reason: str
    days_elapsed: float
    resolved: int
    calibration_error: float | None

    @property
    def ready(self) -> bool:
        return self.phase is not Phase.OBSERVE


def assess_phase_a(
    *,
    started_at: datetime,
    now: datetime,
    resolved: int,
    calibration_error: float | None,
    criteria: PhaseCriteria = DEFAULT_PHASE_CRITERIA,
) -> PhaseAssessment:
    """Both bars, whichever takes longer (Section 11).

    `calibration_error is None` means the check could not be run at all. That
    holds the market in Phase A and says so, rather than passing it because
    nothing failed. Section 4's rule applies to gates as much as to data: a
    failure to measure is not a measurement of success.

    **Calibration is only graded once the volume bar is met, and that is the
    whole of the guard this docstring used to describe and not have.** It said
    None meant "too few resolved predictions to bucket"; `calibration_error`
    returns None only at *zero*, so a market with two settled observations got
    a real number - and on the live board that number was 0.429, printed as
    `calibration error 0.429 > 0.05` next to `2/200 resolved predictions`.

    An expected calibration error is a weighted average of per-bin observed
    FREQUENCIES. From two observations every occupied bin holds one point, so
    the frequency is 0 or 1 and the statistic measures rounding rather than
    calibration. Reporting it as a failed criterion is this project's own
    None-as-False mistake: it sends a reader hunting for a problem in the model
    that is really in the sample size.

    No new threshold is invented for it. Calibration is graded on the sample
    Phase A exits with - `min_resolved` - so below that sample the criterion is
    not yet gradable, and the volume line already says exactly why. Naming both
    would be one fact reported twice.
    """
    elapsed = (now - started_at).total_seconds() / 86400.0
    unmet: list[str] = []
    if elapsed < criteria.min_days:
        unmet.append(f"{elapsed:.1f}/{criteria.min_days} days elapsed")
    if resolved < criteria.min_resolved:
        unmet.append(f"{resolved}/{criteria.min_resolved} resolved predictions")
        # And nothing about calibration - see the docstring. It is not the
        # binding constraint here and cannot be measured on this sample.
    elif calibration_error is None:
        unmet.append("calibration not yet measurable")
    elif calibration_error > criteria.max_calibration_error:
        unmet.append(
            f"calibration error {calibration_error:.3f} > {criteria.max_calibration_error}"
        )

    if unmet:
        return PhaseAssessment(
            phase=Phase.OBSERVE,
            reason="held in Phase A: " + "; ".join(unmet),
            days_elapsed=elapsed,
            resolved=resolved,
            calibration_error=calibration_error,
        )
    return PhaseAssessment(
        phase=Phase.PAPER,
        reason=(
            f"cleared Phase A: {elapsed:.1f} days, {resolved} resolved predictions, "
            f"calibration error {calibration_error:.3f}"
        ),
        days_elapsed=elapsed,
        resolved=resolved,
        calibration_error=calibration_error,
    )


def phase_a_progress(
    *,
    started_at: datetime,
    now: datetime,
    resolved: int,
    criteria: PhaseCriteria = DEFAULT_PHASE_CRITERIA,
) -> float:
    """Section 11's dashboard progress indicator: how far through Phase A a
    market is, on the slower of the two bars."""
    elapsed = (now - started_at) / timedelta(days=criteria.min_days)
    data = resolved / criteria.min_resolved if criteria.min_resolved else 1.0
    return max(0.0, min(1.0, min(elapsed, data)))


def family_size_for(registry) -> int:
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


def staked_wagers(rows: list[dict]) -> list[dict]:
    """The settled rows that are real money: a stake was placed, and it resolved.

    One definition, because there were three and they disagreed. `gate` had it
    right and said why - "a returned stake is not a resolved wager, and Section
    12 keeps it as a distinct settlement state precisely so it does not get
    averaged into one" - while `status` and `dashboard._standing` filtered on
    stake alone, so a void added itself to the denominator and nothing to the
    numerator.

    Ten bets returning +2 units alongside ten voids read **+20.0% at the gate
    and +10.0% in the other two**, for one market, on one screen, with the gate
    the side that promotes. Invisible while Phase A stakes nothing; it fires on
    the first void of Phase B.

    Voids are still COUNTED elsewhere - a count is not money - and that count
    comes from the observation side, which does not use this.
    """
    return [
        row
        for row in rows
        if float(row["stake"]) > 0 and row["result"] != Result.VOID.value
    ]


@dataclass(frozen=True)
class CalibrationBin:
    """One confidence band: what was promised, what happened, how many."""

    low: float
    high: float
    count: int
    predicted: float
    observed: float

    @property
    def gap(self) -> float:
        """Observed minus predicted - probability POINTS, not per cent."""
        return self.observed - self.predicted


def calibration_bins(
    observations: list[tuple[float, Result]], *, bins: int = 10
) -> list[CalibrationBin]:
    """The per-band breakdown the expected calibration error is the mean of.

    One binning with two readers. `calibration_error` folds these into a
    weighted mean of |gap|, and Section 18's reliability panel prints them -
    and the panel had its own copy of this loop, identical line for line. The
    panel exists to EXPLAIN the number, so a binning that drifted from it would
    show a table that does not add up to the statistic beside it.

    `dashboard`'s own docstring already forbids this: it "composes rather than
    recomputes... because a dashboard computing ROI its own way would
    eventually disagree with the gate that promotes on it, and then the
    interesting question is which one is lying." `_standing` was caught
    breaking the same rule on 2026-08-27. This is the second occurrence, in
    the same module.

    Voids are dropped, not counted as losses - a void is the absence of an
    outcome, and scoring it as a failed prediction would penalise a model for a
    postponement. Empty bands are omitted rather than emitted as zeros, which
    are the values of perfect calibration on no evidence.
    """
    resolved = [
        (probability, outcome is Result.WON)
        for probability, outcome in observations
        if outcome is not Result.VOID
    ]
    out: list[CalibrationBin] = []
    width = 1.0 / bins
    for index in range(bins):
        low, high = index * width, (index + 1) * width
        band = [
            (probability, won)
            for probability, won in resolved
            # The first band is closed at the bottom so a prediction of exactly
            # 0.0 lands somewhere; every other band is (low, high].
            if (probability > low or index == 0) and probability <= high
        ]
        if not band:
            continue
        out.append(
            CalibrationBin(
                low=low,
                high=high,
                count=len(band),
                predicted=sum(p for p, _ in band) / len(band),
                observed=sum(1 for _, won in band if won) / len(band),
            )
        )
    return out


def calibration_error(
    observations: list[tuple[float, Result]], *, bins: int = 10
) -> float | None:
    """Expected calibration error over settled predictions.

    The gap between what was promised and what happened, per confidence bucket,
    weighted by how many predictions landed in each. 0.03 means that when this
    model says 60%, the thing happens roughly 57-63% of the time.

    Voids are dropped, not counted as losses. A void is the absence of an
    outcome, and scoring it as a failed prediction would penalise a model for a
    postponement — enough of them and a well-calibrated market would be held in
    Phase A by weather.

    None when there is nothing to measure. Section 4's rule applies to metrics
    as much as to data: a calibration error that could not be computed must not
    come back as 0.0, which is the value of perfect calibration.
    """
    banded = calibration_bins(observations, bins=bins)
    total = sum(band.count for band in banded)
    if not total:
        return None
    return sum(band.count / total * abs(band.gap) for band in banded)


# --------------------------------------------------------------------------
# Multiple comparisons (Section 19)
# --------------------------------------------------------------------------

# Family-wise error rate. The probability that ANY market in the searched set
# produces a false positive, not the probability that a given one does. Those
# are the same number only when exactly one market is ever tested.
FAMILY_ALPHA = 0.05


def corrected_z(family_size: int, *, family_alpha: float = FAMILY_ALPHA) -> float:
    """The z for a two-sided interval, corrected for searching `family_size`
    market/league combinations.

    Bonferroni, deliberately, rather than the less conservative Sidak. Sidak is
    exact only when the tests are independent, and these are emphatically not:
    every combination is scored by the same model class on overlapping seasons,
    so their errors move together. Bonferroni holds under any dependence
    structure, and being slightly too strict is the correct direction to be
    wrong when the consequence of a false positive is real money.

    family_size=1 returns 1.96, so an uncorrected call is still the familiar
    number rather than a silently different one.
    """
    if family_size < 1:
        raise ValueError(f"family_size must be at least 1, got {family_size}")
    from scipy.stats import norm

    return float(norm.ppf(1.0 - (family_alpha / family_size) / 2.0))

