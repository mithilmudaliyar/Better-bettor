"""Data validation & trust layer (Section 4).

"Relevant data isn't the same as trustworthy data." A single bad confirmed
injury report or a stale scrape can quietly corrupt a feature, shift a
prediction, and get treated as gospel.

The governing rule here is Section 4's scraper-failure clause, generalised:
a failure to observe is NEVER the same value as an observation of nothing.
Every function below returns an explicit outcome rather than an empty result
that a caller could mistake for "all clear".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from better_bettor.canonical import canonical_status
from better_bettor.models import Event, OddsQuote
from better_bettor.odds import probability_points


class Reason(StrEnum):
    """Why a record was held back. Mirrors data_validation_log.reason."""

    STRUCTURAL_CHECK_FAILED = "structural_check_failed"
    NO_CORROBORATION = "no_corroboration"
    OUTLIER_SHIFT = "outlier_shift"
    SCRAPE_FAILURE = "scrape_failure"
    SANITY_BOUND = "sanity_bound"
    STALE = "stale"


@dataclass(frozen=True)
class ValidationIssue:
    reason: Reason
    provider: str
    detail: str
    event_key: str | None = None
    observed: dict[str, Any] | None = None


@dataclass(frozen=True)
class ValidationResult:
    """Accepted records plus the issues that held the rest back.

    Both halves are always returned. A caller that only looks at `accepted`
    still cannot mistake a rejection for an absence, because `issues` is
    non-empty and is what gets written to the suspect log.
    """

    accepted: list[Any] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)


# A price observed long before we looked at it is not contemporaneous with the
# trigger that prompted the fetch (Section 22 freshness check). Simulating a
# bet against it would mean betting into a price that was no longer available.
DEFAULT_MAX_STALENESS = timedelta(minutes=10)

# Section 4: hold an update for review when it moves the price far more than
# comparable past updates have.
#
# This was 0.40, described here as "a deliberately loose starting bound, tuned
# once there is history". There is history now, and the bound turned out to be
# not loose but UNREACHABLE. Measured 2026-08-29 over 3,128 consecutive price
# changes on modelled markets, pre-match, at books whose own prices sum to a
# plausible overround - i.e. the population the gate actually sees now that it
# is scoped to what the pipeline consumes:
#
#   percentile   probability shift   relative move
#          50%              0.79pp            2.3%
#          90%              2.01pp            6.2%
#          99%              4.23pp           12.8%
#        99.9%              5.91pp           20.0%
#          MAX             12.85pp           33.7%
#
# The largest relative move in a week is 33.7%. Both bars must be cleared, so
# a 40% bar could not fire on this data at all - not "quiet", structurally
# dead, which is worse than no guard because it is trusted.
#
# The old pair was calibrated against 52 flags of which 41 were the exchange
# LAY ladder, a market this system does not model. Four fifths of the
# calibration set was artefact, and the bound it produced sat above the
# maximum of the real population.
#
# 20% / 2pp is the ~99.9th percentile of each, and yields 3 flags a week - a
# review load a human can actually carry. Recomputed by re-running the
# measurement above; it is a threshold, so it is expected to move again.
DEFAULT_MAX_PRICE_SHIFT = 0.20

# ...and the same move expressed as the thing a price actually means. Both
# bars must be cleared, because a proportional bound alone is mis-scaled for
# the market it is applied to: 40% of a 1.09 favourite is an enormous move and
# 40% of a 167.0 correct-score line is a Tuesday.
#
# Measured over the 102 genuine entries this gate has logged since its own
# `point` fix, re-expressed in probability points:
#
#   h2h and h2h_lay   52 flags, min  8.43pp, median 32.41pp
#   micro-markets     50 flags, min  0.47pp, median  2.90pp, max 33.78pp
#
#   bar   headline kept   micro kept
#   2pp      52/52          36/50
#   5pp      52/52          11/50
#   8pp      52/52           8/50
#
# 5pp keeps EVERY flag on a market this system models, with margin under the
# smallest of them, and drops 39 of 50 long-odds flags that no human would
# act on. The gate exists to be read, and a log whose every line is familiar
# is one nobody reads - the same argument that took `reconcile` from 209 lines
# to the two that were actionable.
#
# The proportional bar is kept rather than replaced: a huge relative move at
# long odds is still worth flagging when it is also a real probability move,
# and requiring both is what leaves that case in.
# 2pp, from the same 2026-08-29 measurement: the 99.9th percentile of the real
# population is 5.91pp, so the old 5pp bar kept only the extreme tail of a
# distribution whose bulk sits under 1.3pp. Paired bars, so this one guards
# against a large RELATIVE move on a longshot meaning almost nothing - 20% of
# a 26.0 line is 0.3pp - exactly as before.
DEFAULT_MIN_PROBABILITY_SHIFT = 0.02


def validate_quotes(
    quotes: list[OddsQuote],
    *,
    now: datetime | None = None,
    max_staleness: timedelta | None = DEFAULT_MAX_STALENESS,
) -> ValidationResult:
    """Sanity-bound and freshness checks on ingested prices.

    The models already reject odds <= 1.0 at construction, so anything arriving
    here is structurally valid; this layer catches what a type cannot — a price
    that is real but too old to have been takeable.
    """
    at = now or datetime.now(UTC)
    accepted: list[OddsQuote] = []
    issues: list[ValidationIssue] = []

    for quote in quotes:
        if quote.observed_at > at + timedelta(minutes=1):
            issues.append(
                ValidationIssue(
                    reason=Reason.SANITY_BOUND,
                    provider=quote.provenance.provider,
                    event_key=quote.event_key,
                    detail=f"observed_at {quote.observed_at.isoformat()} is in the future",
                )
            )
            continue

        source_time = quote.source_updated_at
        if max_staleness is not None and source_time is not None:
            age = at - source_time
            if age > max_staleness:
                issues.append(
                    ValidationIssue(
                        reason=Reason.STALE,
                        provider=quote.provenance.provider,
                        event_key=quote.event_key,
                        detail=(
                            f"price for {quote.market_key}/{quote.outcome_name} last moved "
                            f"{age.total_seconds():.0f}s ago, beyond the "
                            f"{max_staleness.total_seconds():.0f}s freshness bound"
                        ),
                    )
                )
                continue

        accepted.append(quote)

    return ValidationResult(accepted=accepted, issues=issues)


def validate_events(events: list[Event], *, now: datetime | None = None) -> ValidationResult:
    """Section 22: reject a market resolving before its event started, and any
    fixture whose identity we cannot trust."""
    at = now or datetime.now(UTC)
    accepted: list[Event] = []
    issues: list[ValidationIssue] = []

    for event in events:
        if event.home_team.strip().lower() == event.away_team.strip().lower():
            issues.append(
                ValidationIssue(
                    reason=Reason.STRUCTURAL_CHECK_FAILED,
                    provider=event.provenance.provider,
                    event_key=event.event_key,
                    detail=f"a team cannot play itself: {event.home_team!r}",
                )
            )
            continue
        # A fixture far in the past arriving as a *new* event usually means a
        # stale cached page being re-served (Section 4), not a real fixture.
        if event.commence_time < at - timedelta(days=365):
            issues.append(
                ValidationIssue(
                    reason=Reason.STALE,
                    provider=event.provenance.provider,
                    event_key=event.event_key,
                    detail=f"commence_time {event.commence_time.isoformat()} is over a year old",
                )
            )
            continue
        # A provider status we cannot translate. Flagged and NOT rejected: the
        # fixture and its prices are fine, and what is unknown is only whether
        # the match is still on. `canonical.EVENT_STATUSES` lists just the
        # values seen in a real payload, so the first postponement cloudbet
        # ships arrives here - and it must arrive loudly, because the
        # alternative is the state this whole path was already in.
        #
        # Nothing wrote `events.status` until 2026-08-28, so all 312 stored
        # events read `scheduled` and `settle.VOID_STATUSES` could never match:
        # Section 12's void state was built, tested and unreachable. An
        # untranslated status that went unreported would put it straight back
        # there, one provider vocabulary change later.
        if event.provider_status is not None and canonical_status(
            event.provider_status
        ) is None:
            issues.append(
                ValidationIssue(
                    reason=Reason.STRUCTURAL_CHECK_FAILED,
                    provider=event.provenance.provider,
                    event_key=event.event_key,
                    detail=(
                        f"fixture status {event.provider_status!r} does not "
                        "translate; treated as scheduled, which is a guess a "
                        "human should replace with a mapping"
                    ),
                    observed={"provider_status": event.provider_status},
                )
            )
        accepted.append(event)

    return ValidationResult(accepted=accepted, issues=issues)


def check_price_shift(
    previous: float,
    current: float,
    *,
    max_shift: float = DEFAULT_MAX_PRICE_SHIFT,
    min_probability_shift: float = DEFAULT_MIN_PROBABILITY_SHIFT,
) -> ValidationIssue | None:
    """Section 4 outlier gate, applied at ingestion rather than at retrain.

    Returns an issue when a price moves more than `max_shift` proportionally
    AND by more than `min_probability_shift` in implied probability. The update
    is *held for review*, not discarded — a big genuine move is exactly what a
    real injury does, so this flags rather than filters.

    Two bars because one is mis-scaled on its own: see
    `DEFAULT_MIN_PROBABILITY_SHIFT` for the measurement.
    """
    if previous <= 0:
        raise ValueError(f"previous price must be positive, got {previous!r}")
    shift = abs(current - previous) / previous
    probability_shift = abs(1.0 / current - 1.0 / previous)
    if shift <= max_shift or probability_shift <= min_probability_shift:
        return None
    return ValidationIssue(
        reason=Reason.OUTLIER_SHIFT,
        provider="",
        detail=(
            f"price moved {shift:.0%} ({previous:g} -> {current:g}), "
            f"{probability_points(probability_shift)} of implied probability, "
            f"beyond the {max_shift:.0%} / "
            f"{probability_points(min_probability_shift)} review thresholds"
        ),
        observed={
            "previous": previous,
            "current": current,
            "shift": shift,
            "probability_shift": probability_shift,
        },
    )


def scrape_failure(provider: str, detail: str, observed: dict | None = None) -> ValidationIssue:
    """Section 4: an empty, malformed, blocked or captcha'd scrape is an
    explicit failure state.

    This helper exists so the failure has to be constructed deliberately.
    Returning `[]` from a broken scraper — and letting a caller read that as
    "no injuries" or "no change" — is the single most likely way this system
    ends up confidently wrong about a match.
    """
    return ValidationIssue(
        reason=Reason.SCRAPE_FAILURE, provider=provider, detail=detail, observed=observed
    )
