"""The Odds API connector (Section 3 `OddsSource`).

Role in the system: this provider aggregates ~19 UK bookmakers but exposes few
markets per request, and its free tier is 500 requests/month (measured from
`x-requests-remaining`, not assumed). That makes it the *cross-bookmaker
consensus* source of Section 8 — the "is this book an outlier?" feature — polled
infrequently, rather than the high-frequency in-play feed.

Prices are requested in decimal format at source, satisfying Section 3's
"standardize to decimal at ingestion" without a lossy conversion step.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from better_bettor.models import Event, OddsQuote, Provenance, SourceKind, build_event_key
from better_bettor.sources.base import OddsSource, SourceUnavailable

BASE_URL = "https://api.the-odds-api.com/v4"
PROVIDER = "the_odds_api"

# Credits burn as (regions x markets) per call, so widening either multiplies
# the cost rather than adding to it. Kept explicit and configurable.
#
# `totals` is here because without it the market is dead, not merely thinner.
# Measured on the live board 2026-08-26: h2h had 20 books from this provider,
# totals had ZERO - so the only book pricing Over/Under anywhere was cloudbet,
# a single book against the three `predict` requires for a consensus. Every
# totals fixture on every league was declined, silently, since Phase 6
# registered the market. Probed rather than reasoned about: one call with
# markets="h2h" costs 1 credit and returns no totals; the same call with
# "h2h,totals" costs 2 and returns totals from 5 books.
#
# That doubling is real and it sets the loop's cadence - see service.py's
# CREDITS_PER_CALL, which imports these two constants rather than restating
# them, so widening this line cannot silently under-charge the quota guard.
DEFAULT_REGIONS = "uk"
DEFAULT_MARKETS = "h2h,totals"


class TheOddsApiSource(OddsSource):
    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        *,
        regions: str = DEFAULT_REGIONS,
        markets: str = DEFAULT_MARKETS,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        super().__init__()
        if not api_key:
            raise ValueError("the_odds_api requires an API key")
        self._api_key = api_key
        self._regions = regions
        self._markets = markets
        # Section 22: remote content is untrusted input — always bound the
        # request so a hung provider cannot stall the ingestion loop.
        self._client = client or httpx.Client(timeout=timeout)

    def fetch_odds(
        self,
        league_key: str,
        *,
        canonical_key: str | None = None,
        team_alias: Callable[[str], str] | None = None,
    ) -> tuple[list[Event], list[OddsQuote]]:
        self.last_raw = None
        endpoint = f"{BASE_URL}/sports/{league_key}/odds/"
        try:
            response = self._client.get(
                endpoint,
                params={
                    "apiKey": self._api_key,
                    "regions": self._regions,
                    "markets": self._markets,
                    "oddsFormat": "decimal",
                },
            )
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"request failed: {exc}") from exc

        self._record_quota(
            _int_or_none(response.headers.get("x-requests-remaining")),
            _int_or_none(response.headers.get("x-requests-used")),
        )

        if response.status_code == 401:
            raise SourceUnavailable("rejected API key (401)")
        if response.status_code == 429:
            # Explicitly an unavailable source, never "no markets open".
            raise SourceUnavailable("rate limited / quota exhausted (429)")
        if response.status_code >= 400:
            raise SourceUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceUnavailable(f"unparseable JSON: {exc}") from exc

        self._record_raw(endpoint, payload, response.status_code)
        self.last_skipped = Counter()
        return parse_odds_payload(
            payload, league_key=league_key, canonical_key=canonical_key,
            team_alias=team_alias, skipped=self.last_skipped,
        )


def parse_odds_payload(
    payload: Any,
    *,
    league_key: str,
    canonical_key: str | None = None,
    observed_at: datetime | None = None,
    team_alias: Callable[[str], str] | None = None,
    skipped: Counter[str] | None = None,
) -> tuple[list[Event], list[OddsQuote]]:
    """Pure parser, separated from transport so it is unit-testable against
    recorded fixtures (Section 23: connector parsing tests are part of delivery).

    `league_key` is this provider's name for the competition; `canonical_key` is
    the registry's. event_key is built from the canonical one, because providers
    name the same league differently ("soccer_epl" vs
    "soccer-england-premier-league") and keying on the provider's name silently
    splits one match into two events — defeating cross-provider reconciliation.

    Individual malformed quotes are skipped rather than aborting the whole
    batch — one bad price should not discard a live snapshot of every other
    market. The models reject them at construction (Section 22 sanity bounds).
    """
    canonical = canonical_key or league_key
    if not isinstance(payload, list):
        raise SourceUnavailable(f"expected a list of events, got {type(payload).__name__}")

    seen = observed_at or datetime.now(UTC)
    provenance = Provenance(provider=PROVIDER, kind=SourceKind.ODDS, ingested_at=seen)

    events: list[Event] = []
    quotes: list[OddsQuote] = []

    for raw_event in payload:
        commence = _parse_ts(raw_event.get("commence_time"))
        home, away = raw_event.get("home_team"), raw_event.get("away_team")
        if commence is None or not home or not away:
            # Skipping beats guessing - and counting beats skipping quietly.
            # This provider supplies 21 of the 22 books on the board, so a
            # format change here empties it while every other signal still
            # reads healthy. See `Source.last_skipped`.
            if skipped is not None:
                skipped[
                    "unparseable kickoff" if commence is None else "missing team name"
                ] += 1
            continue
        if team_alias is not None:
            home, away = team_alias(home), team_alias(away)

        event_key = build_event_key(canonical, home, away, commence)
        events.append(
            Event(
                event_key=event_key,
                sport_key=raw_event.get("sport_key") or league_key,
                league_key=canonical,
                home_team=home,
                away_team=away,
                commence_time=commence,
                provider_event_id=raw_event.get("id"),
                provenance=provenance,
            )
        )

        for book in raw_event.get("bookmakers", []):
            book_key = book.get("key")
            if not book_key:
                if skipped is not None:
                    skipped["bookmaker with no key"] += 1
                continue
            for market in book.get("markets", []):
                market_key = market.get("key")
                if not market_key:
                    if skipped is not None:
                        skipped["market with no key"] += 1
                    continue
                updated = _parse_ts(market.get("last_update"))
                for outcome in market.get("outcomes", []):
                    quote, reason = _build_quote(
                        event_key=event_key,
                        market_key=market_key,
                        book_key=book_key,
                        outcome=outcome,
                        observed_at=seen,
                        source_updated_at=updated,
                        provenance=provenance,
                    )
                    if quote is not None:
                        quotes.append(quote)
                    elif reason is not None and skipped is not None:
                        skipped[reason] += 1

    return events, quotes


def _build_quote(
    *,
    event_key: str,
    market_key: str,
    book_key: str,
    outcome: dict[str, Any],
    observed_at: datetime,
    source_updated_at: datetime | None,
    provenance: Provenance,
) -> tuple[OddsQuote | None, str | None]:
    """The quote, and why there is none."""
    name, price = outcome.get("name"), outcome.get("price")
    if not name or price is None:
        return None, "outcome missing a name or a price"
    try:
        return OddsQuote(
            event_key=event_key,
            market_key=market_key,
            outcome_name=name,
            decimal_odds=float(price),
            bookmaker_key=book_key,
            observed_at=observed_at,
            source_updated_at=source_updated_at,
            point=outcome.get("point"),
            provenance=provenance,
        ), None
    except (ValueError, TypeError):
        # Section 22: a malformed price is rejected, never coerced into
        # something plausible that would quietly corrupt a feature - and
        # counted, so a provider-side change is not an empty board nobody
        # queries.
        return None, "quote failed validation"


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
