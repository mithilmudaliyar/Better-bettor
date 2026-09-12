"""Odds format conversion (Section 3).

"Standardize all odds to decimal format internally at ingestion time, converting
from American/fractional as needed — every downstream P&L, ROI, and staking
calculation should assume decimal odds so the math stays unambiguous regardless
of which API a given price came from."

Every function here raises on input it cannot convert honestly. Returning a
plausible-looking number for a malformed price would silently corrupt staking
and P&L, which is precisely the Section 2 no-silent-assumptions failure.
"""

from __future__ import annotations

from fractions import Fraction

# American odds express a stake/return ratio against 100 and are undefined in
# (-100, 100): there is no such thing as a +50 line.
_MIN_ABS_AMERICAN = 100


def probability_points(value: float, *, places: int = 1) -> str:
    """A DIFFERENCE between two probabilities, in points, never as a percentage.

    Lives here because everything above this module needs it and this module
    needs nothing: `confidence` owned the only copy, `buckets` renders the same
    quantity and had its own percent formatter, and `confidence` itself dropped
    the unit at the one site that reports a bucket's gap.

    Why it matters, from the case that produced it. `confidence`'s edge is
    `model - market`, a difference between two probabilities, and `predict`
    prints a different quantity under the same word - `p x price - 1`, the
    expected return per unit staked. On one Mainz fixture the two read **+18.8%
    and +43.1%**: one in the panel a human reads before sizing a bet, one in
    the command listing the picks. Both correct, neither the other, so the unit
    has to say which.

    A calibration gap is the same kind of quantity: observed rate minus claimed
    rate. `-4.42%` invites a reader to take it for a relative error of four per
    cent rather than four points of probability, on the table Section 14 uses
    to decide whether a price band behaves as the model says.
    """
    return f"{value * 100:+.{places}f}pp"


def american_to_decimal(american: float) -> float:
    """+150 -> 2.5,  -200 -> 1.5"""
    if abs(american) < _MIN_ABS_AMERICAN:
        raise ValueError(f"american odds must be <= -100 or >= +100, got {american!r}")
    if american > 0:
        return american / 100.0 + 1.0
    return 100.0 / abs(american) + 1.0


def fractional_to_decimal(fractional: str) -> float:
    """'5/2' -> 3.5,  '1/2' -> 1.5"""
    text = fractional.strip()
    try:
        frac = Fraction(text)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"unparseable fractional odds {fractional!r}") from exc
    if frac <= 0:
        raise ValueError(f"fractional odds must be positive, got {fractional!r}")
    return float(frac) + 1.0


def to_decimal(value: float | str, fmt: str) -> float:
    """Convert a price in `fmt` ('decimal' | 'american' | 'fractional') to decimal.

    The format is passed explicitly rather than sniffed from the value, because
    guessing is ambiguous in exactly the cases that matter: 2.5 is a valid
    decimal price *and* a plausible mis-typed American one.
    """
    match fmt:
        case "decimal":
            return float(value)
        case "american":
            return american_to_decimal(float(value))
        case "fractional":
            return fractional_to_decimal(str(value))
        case _:
            raise ValueError(f"unknown odds format {fmt!r}")


def remove_vig(decimal_odds: list[float]) -> list[float]:
    """Normalize a set of decimal odds for one market into true probabilities
    summing to 1 (Section 8: "implied probability & vig removal from the odds").

    Uses the multiplicative method: divide each raw implied probability by the
    overround. This is the standard simple approach; it slightly understates
    the favourite-longshot bias that proportional methods try to correct, which
    is acceptable for a feature but is noted here so a later upgrade is a known
    option rather than a rediscovered surprise.
    """
    if not decimal_odds:
        raise ValueError("cannot de-vig an empty market")
    if any(o <= 1.0 for o in decimal_odds):
        raise ValueError(f"all decimal odds must be > 1.0, got {decimal_odds!r}")
    implied = [1.0 / o for o in decimal_odds]
    overround = sum(implied)
    return [p / overround for p in implied]
