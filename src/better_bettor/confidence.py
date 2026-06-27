"""Confidence tiers a pick has to EARN (Section 15).

A raw probability is not confidence. Section 15 is blunt about the two ways that
goes wrong, and both are guarded here:

  - **A high number is not an edge.** 70% against a market implying 68% is a
    thin edge wearing a confident-sounding number. The tier comes from the edge
    over the market, not from the probability alone. That edge is a difference
    between two probabilities, so it is reported in probability POINTS - 70%
    against 68% is +2.0pp, and it is not a 2% return. `predict` prints the
    return (`p x price - 1`) under the same word "edge"; the units are what
    keep the two apart.
  - **A tier has to have earned its name.** "High confidence" is only available
    where that odds bucket has actually hit its stated win rate over a real
    sample - the Section 14 calibration check. The system must not be able to
    call something a sure shot because the number was big.

`INSUFFICIENT_DATA` is kept strictly apart from `NO_BET`. They sit next to each
other in a list and mean opposite things: no-bet is a market that was evaluated
and found not worth backing; insufficient-data is a market that could not be
evaluated honestly at all. Collapsing them turns "we do not know" into "we
checked", which is the failure Section 4 spends its whole length on.

On the archive as it stands **nothing can reach HIGH**, because every odds
bucket is miscalibrated (Section 14's table). That is the mechanism working.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from better_bettor import explain
from better_bettor.buckets import (
    CALIBRATION_TOLERANCE,
    DEFAULT_BUCKETS,
    BucketStats,
    bucket_for,
)
from better_bettor.odds import probability_points

# Edge over the de-vigged market, in probability points. Configurable, and a
# starting point rather than a tuned answer.
STRONG_EDGE = 0.05
MODERATE_EDGE = 0.03
THIN_EDGE = 0.02

# How far a bucket's actual win rate may sit from its claimed one and still
# count as having hit it.
#
# Imported rather than restated. This used to be its own `0.02` under a comment
# reading "Matches the Section 14 table's own threshold" - an agreement asserted
# and enforced by nothing, so moving one of the two would have left a band
# reading "calibrated" in the bucket table while being denied the HIGH tier on
# the same screen. `dashboard._standing` has already been that defect once.
CALIBRATED_TOLERANCE = CALIBRATION_TOLERANCE


# The unit lives in `odds` now, because `buckets` needs it too and importing
# it from here would close a cycle. This name is kept as the local spelling.
_pp = probability_points


class Tier(StrEnum):
    HIGH = "high-confidence/strong-edge"
    MODERATE = "moderate-edge"
    THIN = "thin-edge/near-coinflip"
    NO_BET = "no-bet"
    INSUFFICIENT_DATA = "insufficient-data"


@dataclass(frozen=True)
class Assessment:
    tier: Tier
    edge: float | None
    reason: str

    @property
    def bettable(self) -> bool:
        return self.tier in (Tier.HIGH, Tier.MODERATE, Tier.THIN)


def assess(
    *,
    probability: float,
    price: float,
    market_probability: float | None,
    bucket: BucketStats | None,
    # Required, not defaulted. None caps, so a default would let a caller that
    # forgot the argument silently cap every pick - a panel that recommends
    # nothing, ever, and looks careful doing it. Forgetting is a TypeError.
    insufficient_history: bool | None,
    strong_edge: float = STRONG_EDGE,
    moderate_edge: float = MODERATE_EDGE,
    thin_edge: float = THIN_EDGE,
) -> Assessment:
    """The tier this pick has earned.

    `market_probability` is the de-vigged market implied probability. None means
    no such number is on hand, which is INSUFFICIENT_DATA - there is nothing to
    have an edge *over*, and calling it no-bet would claim an evaluation that
    never happened.

    The message says "none was recorded" rather than "the market did not price
    it", because None now arrives two ways: the market genuinely did not price
    the outcome, or the pick was logged before the ledger stored what the market
    thought. Both leave this function with nothing to measure against, and only
    the first is a claim about the market - so the wording states the one thing
    that is true in both cases.

    `bucket` is this price band's historical record from Section 14. None, or a
    band with too few bets, caps the pick below HIGH: the tier is a claim about
    a track record, and there is no track record.

    `insufficient_history` is the same flag `features` sets on the fixture: a
    club with fewer prior results than the form window, so every non-price
    feature the model received was imputed. It caps for a DIFFERENT reason than
    `bucket` does - the band may have a perfect record and the model still be
    outside the distribution it was trained on - and the two messages say so
    separately, because merging them would send a reader to look at the band.
    None is "not recorded" and caps too, for the reason `Breaker.tripped` does:
    an unknown is not evidence of history.
    """
    if market_probability is None:
        return Assessment(
            Tier.INSUFFICIENT_DATA,
            None,
            "no de-vigged market probability was recorded for this pick, so "
            "there is no edge to measure",
        )

    edge = probability - market_probability
    if edge < thin_edge:
        return Assessment(
            Tier.NO_BET,
            edge,
            # "does not clear" rather than "is below", because both sides are
            # rendered to one decimal and an edge of 0.0199 against a floor of
            # 0.02 printed as "edge +2.0pp is below the +2.0pp floor" - a true
            # comparison stating its own contradiction. Seen on the live board
            # 2026-08-27. Widening the format instead would spend a digit on
            # every line to fix the one case where two numbers collide.
            f"edge {_pp(edge)} does not clear the {_pp(thin_edge)} floor - "
            "evaluated and not worth backing",
        )

    if insufficient_history is not False:
        # Not a verdict on the edge, a cap on what it can earn. The model was
        # trained only on fixtures where both clubs had a form history; here
        # Elo and every form column sit at their defaults and the price is the
        # only real input left. That is not worthless - `blend` puts the
        # non-price half at ~zero on top of a price - but it is out of
        # distribution, and these fixtures do not land at random in the
        # ranking: with the non-price half defaulted, the model's disagreement
        # with the price is largest exactly where it knows least. Live on
        # 2026-08-28, Elversberg (promoted, zero archive rows) ranked FIRST of
        # ~300 candidates at +17.3pp, and the panel's only caveat was about
        # the price band.
        #
        # Capped rather than dropped, for the reason `features` flags rather
        # than drops it: the caller decides and the reason stays visible.
        return Assessment(
            Tier.INSUFFICIENT_DATA,
            edge,
            f"edge {_pp(edge)} at {price:.2f}, but "
            + (
                "a club in this fixture has too little history, so the "
                "model's non-price features were imputed - it is predicting "
                "outside the distribution it was trained on"
                if insufficient_history
                else "whether this fixture had a form history was not "
                "recorded, which is not the same as its having had one"
            ),
        )

    if bucket is None or not bucket.trustworthy:
        seen = 0 if bucket is None else bucket.bets
        # Deliberately not NO_BET. The edge may well be real; what is missing is
        # any record of whether this price band behaves as the model claims.
        return Assessment(
            Tier.INSUFFICIENT_DATA,
            edge,
            f"edge {_pp(edge)} at {price:.2f}, but this price band has only "
            f"{seen} settled outcome(s) - no track record to earn a tier "
            "from",
        )

    calibrated = (
        bucket.calibration_gap is not None
        and abs(bucket.calibration_gap) <= CALIBRATED_TOLERANCE
    )
    if edge >= strong_edge and calibrated:
        return Assessment(
            Tier.HIGH,
            edge,
            f"edge {_pp(edge)} in a band that has hit its stated win rate "
            f"({bucket.name}, gap {_pp(bucket.calibration_gap)} over "
            f"{bucket.bets} outcome(s))",
        )
    if edge >= strong_edge:
        # The size is there and the track record is not. Section 15 refuses to
        # let a big number buy the top tier on its own.
        return Assessment(
            Tier.MODERATE,
            edge,
            f"edge {_pp(edge)} would be strong, but the {bucket.name} band is "
            f"{bucket.label} - capped below high confidence",
        )
    if edge >= moderate_edge:
        return Assessment(Tier.MODERATE, edge, f"edge {_pp(edge)} at {price:.2f}")
    return Assessment(
        Tier.THIN, edge, f"edge {_pp(edge)} at {price:.2f} - near a coinflip"
    )


def bucket_for_price(
    price: float,
    stats: list[BucketStats],
    *,
    buckets: tuple[tuple[str, float, float], ...] = DEFAULT_BUCKETS,
) -> BucketStats | None:
    """This price's historical band, or None if no band covers it."""
    name = bucket_for(price, buckets)
    return {s.name: s for s in stats}.get(name) if name else None


# --------------------------------------------------------------------------
# Ranking (Section 15's two display modes)
# --------------------------------------------------------------------------

DEFAULT_TOP_N = 3

# Only bettable tiers are ranked at all. An insufficient-data pick has no place
# in a "best bets right now" list, because the whole claim of that list is that
# these were evaluated.
_TIER_ORDER = {Tier.HIGH: 0, Tier.MODERATE: 1, Tier.THIN: 2}


@dataclass(frozen=True)
class RankedPick:
    label: str
    assessment: Assessment
    price: float
    #: Hours since the board last carried this fixture's market, NOT since
    #: this price was first logged - the two diverge, see `_seen`. None means
    #: it was not measured, which is not the same as fresh.
    seen_hours_ago: float | None = None
    #: Section 16's account of why this number is not the number shown last
    #: time, or None when there was no previous observation or it did not move.
    shift: str | None = None

    @property
    def sort_key(self) -> tuple[int, float]:
        return (
            _TIER_ORDER.get(self.assessment.tier, 9),
            -(self.assessment.edge or 0.0),
        )


def best_bets(
    picks: list[RankedPick], *, top_n: int = DEFAULT_TOP_N
) -> list[RankedPick]:
    """The top N across everything currently open, tier first then edge size.

    Tier before edge on purpose: a big edge in a band with no track record is
    exactly the pick Section 15 does not want at the top of a list, and sorting
    by edge alone would put it there.
    """
    bettable = [p for p in picks if p.assessment.bettable]
    return sorted(bettable, key=lambda p: p.sort_key)[:top_n]


def _seen(hours: float | None) -> str:
    """How long since the board last carried this market, stated not implied.

    The panel's title is "right now" and its rows are ledger entries, which are
    a record of what was seen at a tick. This module's own dedupe argues three
    separate times that a candidate must not be shown "at prices no longer on
    offer" - and then keeps the newest of several stale rows without ever
    asking how old the survivor is. Measured on the live board 2026-08-27, the
    candidates spanned **7.8 h to 20.3 h** old, from two different ticks, and
    every one of them rendered identically.

    Dropping them would be worse: at a 28-hour cadence the freshest row that
    can exist is most of a day old, so an age bound tight enough to mean
    anything empties the panel, and one loose enough to keep it says nothing.
    The honest fix is to put the number next to the price.

    **And the first version of that number was the wrong one, in the direction
    that flatters exactly the wrong pick.** It read `predicted_at` off the
    surviving row - but `Pick.idempotency_key` includes the price, so an
    unchanged price writes NO row and its age grows with every tick that
    confirms it. The number measured how long since the price last MOVED,
    which is anti-correlated with the freshness the panel claims: a price
    standing untouched for three ticks - the one most likely still on offer -
    rendered as the stalest thing on the board. Measured 2026-08-28,
    `crystalpalace:manchestercity` h2h read **37.5 h** against a quote the
    board carried **25.4 h** ago.

    So the age is taken per (fixture, market): the newest observation of ANY
    outcome in it is when `predict` last read that market off the board. It
    needs no second query, and it can only UNDER-state freshness - a market on
    the board where nothing at all moved writes no row and keeps its older
    stamp - which is the safe direction for a staleness warning.

    An unmeasured age reads as unknown, never as fresh.
    """
    if hours is None:
        return "seen ?"
    return f"seen {hours:.1f}h ago"


def render(picks: list[RankedPick], *, top_n: int = DEFAULT_TOP_N) -> str:
    """Both display modes: the full browsable list, then the filtered top N."""
    if not picks:
        return "No candidate picks."

    lines = ["All candidates", ""]
    for p in sorted(picks, key=lambda p: p.sort_key):
        edge = (
            "n/a".rjust(8)
            if p.assessment.edge is None
            else _pp(p.assessment.edge).rjust(8)
        )
        lines.append(
            f"  {p.label:<40}{p.price:>7.2f}{edge}  "
            f"{p.assessment.tier:<18}{_seen(p.seen_hours_ago)}"
        )
        lines.append(f"      {p.assessment.reason}")
        if p.shift:
            lines.append(f"      {p.shift}")

    top = best_bets(picks, top_n=top_n)
    lines += ["", f"Best bets right now (top {top_n})", ""]
    if not top:
        lines += [
            "  None. Every candidate is either no-bet or insufficient-data, and",
            "  neither belongs in a list whose claim is that these were",
            "  evaluated and found worth backing.",
        ]
    else:
        lines += [
            f"  {i}. {p.label}  {p.price:.2f}  {p.assessment.tier}  "
            f"{_seen(p.seen_hours_ago)}"
            for i, p in enumerate(top, 1)
        ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Section 18's live recommendations panel, built from open predictions
# --------------------------------------------------------------------------


def picks_from_open(
    rows: list[dict],
    bucket_stats: list[BucketStats],
    *,
    now: datetime | None = None,
    resolve_event_key: Callable[[dict], str] | None = None,
) -> list[RankedPick]:
    """Turn unsettled predictions into ranked candidates.

    **One outcome observed many times is one candidate, at the newest price.**
    The loop re-predicts an open fixture on every tick, so the ledger holds a
    snapshot per tick. Ranking all of them would let a single fixture fill a
    "best bets right now" list with four copies of itself, three of them at
    prices no longer on offer - so only the most recent row per (event, market,
    outcome) survives.

    **The market probability is read, never re-derived.** It cannot be recovered
    from these rows: `odds_at_prediction` is the BEST price across books, and
    de-vigging a set of best prices de-vigs a book whose overround is near zero,
    which inflates every edge computed from it. A row written before the column
    existed has None, and None is INSUFFICIENT_DATA - the pick is not evaluated
    against a guess.

    **A fixture that has kicked off is not a candidate.** These rows come from
    `open_predictions`, which means "no settlement yet" - and a match played two
    days ago whose result the archive has not published is unsettled. That is
    right for settling and wrong for recommending: the dashboard was offering
    picks on matches already played, at prices nobody can take. The two
    questions share a query and not an answer.

    **One FIXTURE is one candidate, not one stored key.** `resolve_event_key`
    maps a row to the key its fixture carries today, and without it the ranking
    is per stored key - which stopped being per fixture the moment the alias
    layer landed. A prediction logged before an alias stays open under the old
    key, so the panel offered `lille:parissaintgermain Away` and
    `lille:parissg Away` as two candidates, `barcelona:athleticbilbao` and
    `barcelona:athbilbao` as two more, and Racing Santander v Elche as three.
    Every duplicate but the newest is a price nobody can take, which is the
    exact failure the per-tick dedupe above was built to prevent - arriving
    through a second identity rather than a second tick.

    **The age of the surviving row is carried out, not discarded.** Keeping the
    newest of several stale rows does not make any of them fresh, and every
    argument above is about a price nobody can take any more. `seen_hours_ago`
    is what lets the panel say so - see `_seen`.

    **Unknown kickoff is not a future kickoff.** A row whose event carries no
    `commence_time` is dropped rather than assumed live. Recommending a bet is
    the one place guessing costs money, and an absent timestamp is not evidence
    that a match has not started.
    """
    now = now or datetime.now(UTC)
    resolve = resolve_event_key or (lambda row: row["event_key"])
    newest: dict[tuple[str, str, str], dict] = {}
    # The observation before the newest, kept rather than discarded: Section 16
    # requires a number that is not the number shown last time to SAY so, and
    # `explain.describe_shift` - written and tested for exactly this - had no
    # caller. The dedupe above threw away the only evidence a move had happened.
    previous: dict[tuple[str, str, str], dict] = {}
    # When the BOARD last carried this fixture's market, which is a different
    # question from when this price was first seen - see `_seen`.
    board: dict[tuple[str, str], datetime] = {}
    for row in rows:
        kickoff = row.get("commence_time")
        if kickoff is None or kickoff <= now:
            continue
        event_key = resolve(row)
        market = (event_key, row["market_key"])
        latest = board.get(market)
        if latest is None or row["predicted_at"] > latest:
            board[market] = row["predicted_at"]
        key = (event_key, row["market_key"], row["outcome_name"])
        seen = newest.get(key)
        if seen is None or row["predicted_at"] > seen["predicted_at"]:
            if seen is not None:
                previous[key] = seen
            newest[key] = row
        elif (
            key not in previous
            or row["predicted_at"] > previous[key]["predicted_at"]
        ):
            previous[key] = row

    picks: list[RankedPick] = []
    for (event_key, market_key, outcome_name), row in newest.items():
        price = float(row["odds_at_prediction"])
        market_probability = row.get("market_probability")
        probability = float(row["predicted_probability"])
        before = previous.get((event_key, market_key, outcome_name))
        was = None if before is None else float(before["predicted_probability"])
        picks.append(
            RankedPick(
                seen_hours_ago=(
                    now - board[(event_key, market_key)]
                ).total_seconds()
                / 3600,
                label=f"{event_key} {outcome_name} ({market_key})",
                shift=(
                    explain.describe_shift(outcome_name, was, probability)
                    if explain.moved(was, probability)
                    else None
                ),
                assessment=assess(
                    probability=probability,
                    price=price,
                    market_probability=(
                        None if market_probability is None else float(market_probability)
                    ),
                    bucket=bucket_for_price(price, bucket_stats),
                    insufficient_history=row.get("insufficient_history"),
                ),
                price=price,
            )
        )
    return picks
