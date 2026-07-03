"""Connector interfaces and quota-aware provider selection (Sections 3, 5, 22).

Section 3 requires three *separate* interfaces. Collapsing them is the failure
mode it calls out by name: treating a stats feed's implied probability, or an
unconfirmed news report, as if it were a live market price.

Section 22 requires rate-limit budgeting. Quota is tracked per provider from
the response itself, which also makes multi-provider failover possible: when
one provider is exhausted, the pool routes to another that still has budget.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from better_bettor.models import Event, OddsQuote, SourceKind


class SourceUnavailable(Exception):
    """Raised when a provider cannot serve a request *honestly*.

    Deliberately distinct from "there is nothing to report" (Section 4): an
    exhausted quota, a blocked page, or a malformed response must never be
    silently read as "no odds" or "no injuries".
    """


@dataclass(frozen=True)
class QuotaState:
    """What a provider has left. `remaining is None` means the provider does not
    advertise a quota — which is not the same as unlimited, so it is recorded as
    unknown rather than assumed generous."""

    provider: str
    remaining: int | None = None
    limit: int | None = None
    resets_at: datetime | None = None
    last_checked: datetime | None = None

    @property
    def is_exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    def with_remaining(self, remaining: int | None, limit: int | None = None) -> QuotaState:
        return replace(
            self,
            remaining=remaining,
            limit=limit if limit is not None else self.limit,
            last_checked=datetime.now(UTC),
        )


@dataclass(frozen=True)
class RawResponse:
    """The provider's answer exactly as it arrived.

    Section 3 stores raw alongside normalized so a parser bug is recoverable
    from history instead of needing the moment re-observed — which, for a live
    price, is impossible.
    """

    endpoint: str
    payload: Any
    http_status: int | None = None


class Source(ABC):
    """Common base. Every connector reports its own quota so the pool can route
    around an exhausted one rather than burning a request to discover it."""

    kind: SourceKind
    provider: str

    def __init__(self) -> None:
        self._quota = QuotaState(provider=self.provider)
        # Set by fetch_* on every parsed response; the caller decides whether to
        # persist it. Cleared at the start of each call so a stale payload can
        # never be stored against a later, failed fetch.
        self.last_raw: RawResponse | None = None
        # What the parser threw away, by reason. Section 4's governing rule is
        # that a failure to observe never collapses into an observation of
        # nothing - and every live connector was silently `continue`-ing past a
        # fixture with an unparseable kickoff or a missing team name. If a
        # provider changed one field's format, every event would vanish, the
        # tick would record `success`, and the watchdog would read RUNNING.
        # Silence that looks like health.
        #
        # `football_data` has always returned its skips and `backfill` has
        # always printed them. This is that lesson reaching the siblings it
        # never travelled to.
        self.last_skipped: Counter[str] = Counter()

    def _record_raw(self, endpoint: str, payload: Any, http_status: int | None = None) -> None:
        self.last_raw = RawResponse(endpoint=endpoint, payload=payload, http_status=http_status)

    @property
    def quota(self) -> QuotaState:
        return self._quota

    def _record_quota(self, remaining: int | None, limit: int | None = None) -> None:
        self._quota = self._quota.with_remaining(remaining, limit)

    @property
    def is_available(self) -> bool:
        return not self._quota.is_exhausted


class OddsSource(Source):
    """A real, bettable market price. Only these feed P&L and CLV."""

    kind = SourceKind.ODDS

    @abstractmethod
    def fetch_odds(
        self,
        league_key: str,
        *,
        canonical_key: str | None = None,
        team_alias: Callable[[str], str] | None = None,
    ) -> tuple[list[Event], list[OddsQuote]]:
        """Return normalized events and their current quotes.

        `league_key` is THIS provider's name for the competition; `canonical_key`
        is the registry's. Implementations must build event_key from the
        canonical one — keying on the provider's own name splits a single match
        into one event per provider and silently defeats reconciliation.

        `team_alias` resolves this provider's club names to the registry's
        canonical ones (registry.League.canonical_team) and must be applied
        before event_key is built, for the same reason: "Bournemouth" and
        "AFC Bournemouth" are one fixture, and without it they are two.

        Raises SourceUnavailable rather than returning empty lists when the
        provider could not be queried — an empty result means "this league has
        no open markets", which is a different fact.
        """


class StatsSource(Source):
    """Context features. Never a market price, never bettable."""

    kind = SourceKind.STATS


class NewsSource(Source):
    """Injuries, suspensions, lineups. Everything here starts UNCONFIRMED and is
    promoted only by the Section 4 validation layer, never by the connector."""

    kind = SourceKind.NEWS


class OddsSourcePool:
    """Routes a request to a provider that still has budget (Section 22).

    Providers are tried in the configured order, which is a priority order, not
    a round-robin: the first entry is the preferred source and later entries are
    fallbacks used when it is exhausted or failing.

    Deliberately NOT a way to multiply one provider's free quota across several
    accounts — that violates essentially every provider's terms and risks the
    key ban Section 2 forbids. This routes across *different* providers, each
    used within its own limits.
    """

    def __init__(self, sources: list[OddsSource]) -> None:
        if not sources:
            raise ValueError("pool needs at least one source")
        self._sources = list(sources)

    @property
    def sources(self) -> list[OddsSource]:
        return list(self._sources)

    def fetch_odds(self, league_key: str) -> tuple[list[Event], list[OddsQuote]]:
        """Try each available provider in priority order.

        Every price returned carries its own provider in `provenance`, so a
        failover is visible in the data rather than masquerading as a line move
        — comparing a price from provider A against one from provider B would
        otherwise fabricate market movement that never happened (Section 8).
        """
        errors: list[str] = []
        for source in self._sources:
            if not source.is_available:
                errors.append(f"{source.provider}: quota exhausted")
                continue
            try:
                return source.fetch_odds(league_key)
            except SourceUnavailable as exc:
                errors.append(f"{source.provider}: {exc}")
        raise SourceUnavailable(
            f"no odds source could serve {league_key!r} - " + "; ".join(errors)
        )
