"""Normalized internal schema (Section 3).

Everything ingested from any source is converted into these types before it
reaches storage, so downstream code never sees a provider's native shape.

Two rules are enforced *at construction* rather than by convention, so invalid
data cannot exist in the system at all (Section 22 sanity bounds):

  - decimal odds must be > 1.0
  - every timestamp must be timezone-aware UTC
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

# Section 22: "reject and flag decimal odds <= 1.0". A quote at exactly 1.0
# implies a 100% probability and a zero-profit bet; below it is nonsense.
MIN_DECIMAL_ODDS = 1.0


class EventStatus(StrEnum):
    """Exactly the values `events.status` accepts, so the CHECK constraint and
    the model cannot disagree about what a fixture may be."""

    SCHEDULED = "scheduled"
    LIVE = "live"
    FINISHED = "finished"
    POSTPONED = "postponed"
    ABANDONED = "abandoned"
    CANCELLED = "cancelled"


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
    #: Our vocabulary, and the enum `events.status` enforces. Defaults to
    #: scheduled, which is what it has always been in practice: nothing wrote
    #: this column until 2026-08-28, so every one of 312 stored events read
    #: `scheduled` and `settle.VOID_STATUSES` could never match. Section 12's
    #: void state was built, tested and unreachable.
    status: EventStatus = EventStatus.SCHEDULED
    #: What the provider actually called it, recorded verbatim per Section 3.
    #: A status we cannot translate leaves `status` at its safe default and is
    #: reported - never mapped to a void, because voiding a bet on a guess pays
    #: money out on one.
    provider_status: str | None = None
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
        """Section 22: a retried request or overlapping scheduler run must never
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
    """Section 22: UTC everywhere internally, converted to local only for display.

    A naive datetime is rejected rather than assumed to be UTC — silently
    guessing a timezone is exactly the kind of assumption that makes
    'is this match already live?' quietly wrong across time zones.
    """
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware (UTC); got naive {value!r}")
    return value.astimezone(UTC)


def build_event_key(sport_key: str, home_team: str, away_team: str, commence: datetime) -> str:
    """Canonical cross-provider event identity.

    Uses the UTC date rather than the full timestamp because providers disagree
    on exact kickoff by minutes; they do not disagree on the day. Team names are
    normalized by the alias layer before reaching here (see registry).
    """
    day = require_utc(commence, "commence").strftime("%Y-%m-%d")
    return f"{sport_key}:{day}:{team_slug(home_team)}:{team_slug(away_team)}"


def team_slug(name: str) -> str:
    """The one normalization event identity is built from.

    Public and imported by `registry`, which used to carry a byte-identical
    copy under a docstring asserting the two were the same. A fact written in
    one file is not enforced in another: had either drifted, every alias would
    have kept matching the registry's spelling and none would have matched the
    key it was supposed to merge, silently.
    """
    return "".join(ch for ch in name.lower() if ch.isalnum())


class MatchResult(BaseModel):
    """A finished match's outcome — the training label (Sections 3, 9).

    Separate from `Event` because a result is a fact about the past, while an
    event is a fixture that may still move. `result` is derived from the score
    rather than stored alongside it: a label that can disagree with its own
    score eventually does, and the model then trains on noise.
    """

    model_config = ConfigDict(frozen=True)

    event_key: str
    league_key: str
    home_team: str
    away_team: str
    kickoff: datetime
    # False when the source published only a date. Any "hours before kickoff"
    # feature derived from it is then wrong by up to a day, so the imprecision
    # travels with the record instead of being silently forgotten.
    kickoff_is_exact: bool = True
    home_goals: int
    away_goals: int
    ht_home_goals: int | None = None
    ht_away_goals: int | None = None
    stats: dict[str, float | int | str] = {}
    provenance: Provenance

    @field_validator("kickoff")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return require_utc(v, "kickoff")

    @field_validator("home_goals", "away_goals", "ht_home_goals", "ht_away_goals")
    @classmethod
    def _non_negative(cls, v: int | None) -> int | None:
        if v is not None and v < 0:
            raise ValueError(f"goals cannot be negative, got {v!r}")
        return v

    @property
    def result(self) -> str:
        """'H' / 'D' / 'A', derived rather than stored, so it cannot contradict
        the score it is supposed to summarize."""
        if self.home_goals > self.away_goals:
            return "H"
        return "A" if self.away_goals > self.home_goals else "D"


class HistoricalOdds(BaseModel):
    """An opening and/or closing price from a published archive.

    Deliberately NOT an OddsQuote. A quote carries `observed_at` — the instant
    we saw the price — and these have no such instant: the publisher supplies
    two snapshots per match with no timestamp for either. Forcing them into the
    tick series would mean inventing observation times, and every point-in-time
    guarantee downstream rests on those being real.
    """

    model_config = ConfigDict(frozen=True)

    event_key: str
    market_key: str
    outcome_name: str
    bookmaker_key: str
    point: float | None = None
    open_odds: float | None = None
    close_odds: float | None = None
    provenance: Provenance

    @field_validator("open_odds", "close_odds")
    @classmethod
    def _sane_price(cls, v: float | None) -> float | None:
        if v is not None and not v > MIN_DECIMAL_ODDS:
            raise ValueError(f"decimal odds must be > {MIN_DECIMAL_ODDS}, got {v!r}")
        return v

    @model_validator(mode="after")
    def _at_least_one_price(self) -> HistoricalOdds:
        # An all-NULL row says "this book priced this market" while carrying no
        # price — indistinguishable downstream from a book that did quote and
        # whose number we lost.
        if self.open_odds is None and self.close_odds is None:
            raise ValueError("a historical odds row needs an opening or a closing price")
        return self


class Availability(StrEnum):
    """How much a player's participation is in doubt.

    Three levels rather than a boolean, because "out" and "doubtful" have very
    different consequences and collapsing them loses the distinction the market
    itself trades on. A doubtful key player moves a line; a confirmed absence
    has usually already moved it.
    """

    OUT = "out"
    DOUBTFUL = "doubtful"
    AVAILABLE = "available"


class TeamNewsItem(BaseModel):
    """One player's availability for one fixture (Sections 3, 4).

    Deliberately not folded into `Event` or `MatchResult`. It is a claim about a
    fixture made by a source at a moment, and Section 4's rule is that such
    claims start UNCONFIRMED and are promoted only by the validation layer —
    which is impossible to enforce if the claim is written straight into the
    fixture it describes.

    `observed_at` is the load-bearing field and the one most likely to be filled
    in carelessly. Team news is only worth anything if it is known BEFORE the
    price it is being compared against; a record whose observation time is the
    time we happened to download it says nothing about when the information
    existed. `observed_at_is_exact` carries that doubt forward rather than
    letting it be forgotten, exactly as `kickoff_is_exact` does on MatchResult.
    """

    model_config = ConfigDict(frozen=True)

    event_key: str
    league_key: str
    team: str
    player: str
    availability: Availability
    # The provider's own words, kept verbatim. Normalising "Knee Injury" and
    # "Injury" into one bucket at ingestion throws away the only thing that
    # could later distinguish them.
    reason: str | None = None
    observed_at: datetime
    # False when the provider gave no observation time and the download time was
    # substituted. Any "known before the opening price" test on such a record is
    # unsound, and this is what makes that checkable rather than assumed.
    observed_at_is_exact: bool = True
    provenance: Provenance

    @field_validator("observed_at")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return require_utc(v, "observed_at")

    @field_validator("team", "player")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("team and player must be non-empty")
        return v.strip()
