"""Normalized internal schema (Section 3).

Everything ingested from any source is converted into these types before it
reaches storage, so downstream code never sees a provider's native shape.

Two rules are enforced *at construction* rather than by convention, so invalid
data cannot exist in the system at all (Section 21 sanity bounds):

  - decimal odds must be > 1.0
  - every timestamp must be timezone-aware UTC
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator

# Section 21: "reject and flag decimal odds <= 1.0". A quote at exactly 1.0
# implies a 100% probability and a zero-profit bet; below it is nonsense.
MIN_DECIMAL_ODDS = 1.0


class SourceKind(StrEnum):
    """Section 3 keeps these strictly separate.

    A huge failure mode in naive betting bots is treating a stats feed's
    implied probability, or an unconfirmed news report, as a live market price.
    """

    ODDS = "odds"
    STATS = "stats"
    NEWS = "news"
    SIGNAL = "signal"


class Confirmation(StrEnum):
    """Section 4 trust ladder. Only CORROBORATED/OFFICIAL may trigger a
    re-prediction; UNCONFIRMED is recorded but never treated as fact."""

    UNCONFIRMED = "unconfirmed"
    CORROBORATED = "corroborated"
    OFFICIAL = "official"


class Provenance(BaseModel):
    """Where a record came from. Section 3 requires scraped data stay
    distinguishable from clean API data all the way downstream, and Section 4
    requires trust-weighting rather than flattening everything to one level."""

    model_config = ConfigDict(frozen=True)

    provider: str  # e.g. "the_odds_api", "api_football", "football_data_couk"
    kind: SourceKind
    ingested_at: datetime
    is_scraped: bool = False
    confirmation: Confirmation = Confirmation.OFFICIAL

    @field_validator("ingested_at")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return require_utc(v, "ingested_at")


class Event(BaseModel):
    """A single fixture. `event_key` is our canonical identity, deliberately
    derived from sport+teams+date rather than any provider's id, so the same
    match ingested from two providers reconciles to one event."""

    model_config = ConfigDict(frozen=True)

    event_key: str
    sport_key: str
    league_key: str
    home_team: str
    away_team: str
    commence_time: datetime
    provider_event_id: str | None = None
    provenance: Provenance

    @field_validator("commence_time")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return require_utc(v, "commence_time")


class OddsQuote(BaseModel):
    """One price, for one outcome, from one bookmaker, at one instant.

    This is the append-only tick record. `observed_at` is when *we* saw it;
    `source_updated_at` is when the provider says the price last changed. Both
    are kept because look-ahead leakage (Section 3) is judged on what we could
    actually have known, not on what the provider later claims."""

    model_config = ConfigDict(frozen=True)

    event_key: str
    market_key: str  # "h2h", "h2h_lay", "totals", "spreads", ...
    outcome_name: str
    decimal_odds: float
    bookmaker_key: str
    observed_at: datetime
    source_updated_at: datetime | None = None
    point: float | None = None  # handicap / total line, where the market has one
    provenance: Provenance

    @field_validator("decimal_odds")
    @classmethod
    def _sane_price(cls, v: float) -> float:
        if not v > MIN_DECIMAL_ODDS:
            raise ValueError(f"decimal odds must be > {MIN_DECIMAL_ODDS}, got {v!r}")
        return v

    @field_validator("observed_at", "source_updated_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return None if v is None else require_utc(v, "timestamp")

    @property
    def implied_probability(self) -> float:
        """Raw implied probability, vig included. De-vigging happens in the
        feature layer (Section 8), not here — this stays a faithful record."""
        return 1.0 / self.decimal_odds

    @property
    def idempotency_key(self) -> str:
        """Section 21: a retried request or overlapping scheduler run must never
        double-write. Keyed on the identity of the observation itself."""
        return "|".join(
            (
                self.provenance.provider,
                self.bookmaker_key,
                self.event_key,
                self.market_key,
                self.outcome_name,
                "" if self.point is None else f"{self.point:g}",
                self.observed_at.isoformat(),
            )
        )


def require_utc(value: datetime, field: str) -> datetime:
    """Section 21: UTC everywhere internally, converted to local only for display.

    A naive datetime is rejected rather than assumed to be UTC — silently
    guessing a timezone is exactly the kind of assumption that makes
    'is this match already live?' quietly wrong across time zones.
    """
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware (UTC); got naive {value!r}")
    return value.astimezone(timezone.utc)


def build_event_key(sport_key: str, home_team: str, away_team: str, commence: datetime) -> str:
    """Canonical cross-provider event identity.

    Uses the UTC date rather than the full timestamp because providers disagree
    on exact kickoff by minutes; they do not disagree on the day. Team names are
    normalized by the alias layer before reaching here (see registry).
    """
    day = require_utc(commence, "commence").strftime("%Y-%m-%d")
    return f"{sport_key}:{day}:{_slug(home_team)}:{_slug(away_team)}"


def _slug(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())
