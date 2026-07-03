"""odds-api.io connector (Section 3 `OddsSource`).

Role in the system, and why it is worth a third odds provider at all: the free
plan allows **100 requests per hour**, against The Odds API's 500 per *month*.
That is the difference between a snapshot every other day and continuous
observation, and Phase A (Section 11) is measured in resolved predictions over
elapsed days — a clock that only runs if the loop does.

What the free plan does NOT give, established by asking it rather than by
assuming:

  - **Two bookmakers, maximum.** A third selection is refused outright.
  - **Recreational books only.** Betfair Exchange and the other sharp/exchange
    books answer 403 with an explicit "paid plans" message.

Both matter downstream. Two books is below the three-book floor the prediction
runner requires for a consensus, so this provider does not replace the
cross-book breadth of The Odds API — it supplements Cloudbet's single book to
reach that floor between the sparser, wider snapshots.

The API is two-step: one call lists a league's events, then one call per event
returns its odds. A league with fourteen fixtures therefore costs fifteen
requests, so roughly six full snapshots an hour — budgeted explicitly below
rather than discovered by being cut off.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from better_bettor.models import Event, OddsQuote, Provenance, SourceKind, build_event_key
from better_bettor.sources.base import OddsSource, SourceUnavailable

BASE_URL = "https://api.odds-api.io/v3"
PROVIDER = "odds_api_io"

# The provider's own market names, kept as the provider writes them. The
# translation to our vocabulary lives in canonical.py, so this file stays a
# faithful record of what was actually said (Section 3).
MONEYLINE = "ML"
TOTALS = "Totals"
SUPPORTED_MARKETS = (MONEYLINE, TOTALS)

# A settled or abandoned fixture carries no bettable price. Requesting odds for
# one spends a request from a 100/hour budget to be told nothing.
UNPRICED_STATUSES = frozenset({"settled", "cancelled", "postponed"})


class OddsApiIoSource(OddsSource):
    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        *,
        bookmakers: tuple[str, ...] = ("1xbet", "888Sport"),
        max_events: int = 20,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        super().__init__()
        if not api_key:
            raise ValueError("odds_api_io requires an API key")
        if len(bookmakers) > 2:
            # Refused here rather than by the provider, so the failure names the
            # plan limit instead of arriving as an opaque 403 mid-snapshot.
            raise ValueError(
                f"the free plan allows at most 2 bookmakers, got {len(bookmakers)}: "
                f"{bookmakers}. Sharps and exchanges are not available on it at all."
            )
        self._api_key = api_key
        self._bookmakers = bookmakers
        # A hard ceiling on requests per snapshot. Without it one busy league
        # weekend silently spends an hour's budget in a single call.
        self._max_events = max_events
        self._client = client or httpx.Client(timeout=timeout)

    def fetch_odds(
        self,
        league_key: str,
        *,
        canonical_key: str | None = None,
        team_alias: Callable[[str], str] | None = None,
    ) -> tuple[list[Event], list[OddsQuote]]:
        self.last_raw = None
        listing = self._get("/events", {"league": league_key, "sport": "football"})
        if not isinstance(listing, list):
            raise SourceUnavailable(f"expected a list of events, got {type(listing).__name__}")

        priced = [
            event
            for event in listing
            if isinstance(event, dict)
            and event.get("status") not in UNPRICED_STATUSES
            and event.get("id") is not None
        ][: self._max_events]

        payloads = [self._get("/odds", {"eventId": event["id"]}) for event in priced]
        # One raw record for the whole snapshot: the listing plus every odds
        # response, so the parse is reproducible from history as one unit
        # rather than as fragments that may not have been fetched together.
        self._record_raw(
            f"{BASE_URL}/events+odds",
            {"events": listing, "odds": payloads},
            200,
        )
        self.last_skipped = Counter()
        return parse_odds_payload(
            payloads,
            league_key=league_key,
            canonical_key=canonical_key,
            team_alias=team_alias,
            skipped=self.last_skipped,
        )

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        try:
            response = self._client.get(
                f"{BASE_URL}{path}",
                params={
                    **params,
                    "apiKey": self._api_key,
                    "bookmakers": ",".join(self._bookmakers),
                },
            )
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"request failed: {exc}") from exc

        self._record_quota(
            _int_or_none(response.headers.get("x-ratelimit-remaining")),
            _int_or_none(response.headers.get("x-ratelimit-limit")),
        )
        if response.status_code == 401:
            raise SourceUnavailable("rejected API key (401)")
        if response.status_code == 403:
            # The plan refusing a book is not an absent market. Section 4: a
            # failure to observe must never read as an observation of nothing.
            raise SourceUnavailable(
                f"plan does not permit this request (403): {response.text[:160]}"
            )
        if response.status_code == 429:
            raise SourceUnavailable("rate limited (429) - 100/hour exhausted")
        if response.status_code >= 400:
            raise SourceUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")
        try:
            return response.json()
        except ValueError as exc:
            raise SourceUnavailable(f"unparseable JSON: {exc}") from exc


def parse_odds_payload(
    payloads: list[Any],
    *,
    league_key: str,
    canonical_key: str | None = None,
    observed_at: datetime | None = None,
    team_alias: Callable[[str], str] | None = None,
    skipped: Counter[str] | None = None,
) -> tuple[list[Event], list[OddsQuote]]:
    """Pure parser, separated from transport so it is testable against a
    recorded payload rather than against the network."""
    seen = observed_at or datetime.now(UTC)
    canonical = canonical_key or league_key
    provenance = Provenance(provider=PROVIDER, kind=SourceKind.ODDS, ingested_at=seen)

    events: list[Event] = []
    quotes: list[OddsQuote] = []

    for payload in payloads:
        if not isinstance(payload, dict):
            if skipped is not None:
                skipped["event was not an object"] += 1
            continue
        commence = _parse_ts(payload.get("date"))
        home, away = payload.get("home"), payload.get("away")
        if commence is None or not home or not away:
            # Skipping beats guessing - and counting beats skipping quietly.
            # This connector is out of `odds_providers` today and one registry
            # line from returning; adding the counter only to the two that run
            # is how the gap comes back with it. See `Source.last_skipped`.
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
                sport_key=(payload.get("sport") or {}).get("slug") or "football",
                league_key=canonical,
                home_team=home,
                away_team=away,
                commence_time=commence,
                provider_event_id=str(payload["id"]) if payload.get("id") else None,
                provenance=provenance,
            )
        )

        for book, markets in (payload.get("bookmakers") or {}).items():
            for market in markets or []:
                quotes.extend(
                    _quotes_for_market(
                        market, event_key=event_key, book=book,
                        observed_at=seen, provenance=provenance,
                    )
                )

    return events, quotes


def _quotes_for_market(
    market: Any, *, event_key: str, book: str, observed_at: datetime, provenance: Provenance
) -> list[OddsQuote]:
    if not isinstance(market, dict) or market.get("name") not in SUPPORTED_MARKETS:
        # Spread and everything else is recorded as unsupported by omission.
        # We do not model it, and inventing a market key for it would put a
        # price in the store that nothing knows how to settle.
        return []

    name = market["name"]
    updated = _parse_ts(market.get("updatedAt"))
    built: list[OddsQuote] = []
    for line in market.get("odds") or []:
        if not isinstance(line, dict):
            continue
        point = _float_or_none(line.get("hdp"))
        outcomes = ("home", "draw", "away") if name == MONEYLINE else ("over", "under")
        for outcome in outcomes:
            quote = _build_quote(
                event_key=event_key, market_key=name, outcome_name=outcome,
                price=line.get(outcome), point=point, book=book,
                observed_at=observed_at, source_updated_at=updated, provenance=provenance,
            )
            if quote is not None:
                built.append(quote)
    return built


def _build_quote(
    *,
    event_key: str,
    market_key: str,
    outcome_name: str,
    price: Any,
    point: float | None,
    book: str,
    observed_at: datetime,
    source_updated_at: datetime | None,
    provenance: Provenance,
) -> OddsQuote | None:
    if price is None:
        return None
    try:
        return OddsQuote(
            event_key=event_key,
            market_key=market_key,
            # Prices arrive as strings ("1.464"). Converted here, at the edge,
            # so nothing downstream ever holds an odds value that is text.
            decimal_odds=float(price),
            outcome_name=outcome_name,
            bookmaker_key=book,
            observed_at=observed_at,
            source_updated_at=source_updated_at,
            point=point,
            provenance=provenance,
        )
    except (ValueError, TypeError):
        # Section 22: a malformed price is rejected, never coerced into
        # something plausible that would quietly corrupt a feature.
        return None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
