"""Cloudbet connector (Section 3 `OddsSource`).

Role in the system, and why it is not interchangeable with The Odds API:

  - Cloudbet is ONE book, but exposes ~21 markets per football match including
    player props, Asian handicap, corners and bookings, and flags live events
    as TRADING_LIVE. That makes it the source for the Section 6 micro-market
    taxonomy and for in-play work.
  - The Odds API is ~19 books but few markets, on a 500/month budget. That makes
    it the cross-book consensus feature of Section 8.

So the two are complementary roles, not redundant copies. The pool can still
fail over between them, but a failover changes *which markets exist*, not just
where the price came from — which is why every quote carries its provider.

NOTE (Section 2): Cloudbet also offers a documented bet-placement API. This
connector deliberately implements read-only odds ingestion ONLY. Any real-money
execution is Phase 12, gated behind the promotion gate and a manual per-market
arm step, and is not reachable from here.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from better_bettor.canonical import canonical_status
from better_bettor.models import (
    Event,
    EventStatus,
    OddsQuote,
    Provenance,
    SourceKind,
    build_event_key,
)
from better_bettor.sources.base import OddsSource, SourceUnavailable

BASE_URL = "https://sports-api.cloudbet.com/pub/v2/odds"
PROVIDER = "cloudbet"

# Cloudbet prices a selection even when it is suspended; only enabled ones are
# genuinely bettable, so anything else is excluded rather than recorded as a
# price we could have taken (a look-ahead-flavoured error, Section 3).
_TRADEABLE = "SELECTION_ENABLED"


class CloudbetSource(OddsSource):
    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
        markets: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__()
        if not api_key:
            raise ValueError("cloudbet requires an API key")
        self._api_key = api_key
        # None = ingest every market the book exposes (Section 6 wants full
        # coverage); a tuple narrows it for a cheap/targeted poll.
        self._markets = markets
        self._client = client or httpx.Client(timeout=timeout)

    def fetch_odds(
        self,
        league_key: str,
        *,
        canonical_key: str | None = None,
        team_alias: Callable[[str], str] | None = None,
    ) -> tuple[list[Event], list[OddsQuote]]:
        self.last_raw = None
        endpoint = f"{BASE_URL}/competitions/{league_key}"
        try:
            response = self._client.get(
                endpoint,
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"request failed: {exc}") from exc

        if response.status_code in (401, 403):
            raise SourceUnavailable(f"rejected API key ({response.status_code})")
        if response.status_code == 429:
            self._record_quota(0)
            raise SourceUnavailable("rate limited (429)")
        if response.status_code >= 400:
            raise SourceUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceUnavailable(f"unparseable JSON: {exc}") from exc

        self._record_raw(endpoint, payload, response.status_code)
        self.last_skipped = Counter()
        return parse_competition_payload(
            payload,
            league_key=league_key,
            canonical_key=canonical_key,
            allowed_markets=self._markets,
            team_alias=team_alias,
            skipped=self.last_skipped,
        )


def parse_competition_payload(
    payload: Any,
    *,
    league_key: str,
    canonical_key: str | None = None,
    observed_at: datetime | None = None,
    allowed_markets: tuple[str, ...] | None = None,
    team_alias: Callable[[str], str] | None = None,
    skipped: Counter[str] | None = None,
) -> tuple[list[Event], list[OddsQuote]]:
    """Pure parser over Cloudbet's nested shape, testable against fixtures.

    Cloudbet nests as: competition -> events -> markets{key} -> submarkets{params}
    -> selections[]. The submarket params carry the period (e.g. "period=ft"), and
    each selection's own `params` carries the handicap/total (e.g. "handicap=-1").

    `canonical_key` is the registry's league name; event_key is built from it so
    the same fixture reconciles with other providers (see the_odds_api).
    """
    canonical = canonical_key or league_key
    seen = observed_at or datetime.now(UTC)
    provenance = Provenance(provider=PROVIDER, kind=SourceKind.ODDS, ingested_at=seen)

    events: list[Event] = []
    quotes: list[OddsQuote] = []

    for raw_event in _iter_events(payload):
        commence = _parse_ts(raw_event.get("cutoffTime"))
        home = _team_name(raw_event.get("home"))
        away = _team_name(raw_event.get("away"))
        if commence is None or not home or not away:
            # Counted, never silent. This `continue` is the whole fixture, so
            # a provider changing one field's format empties the board while
            # the tick still records `success` - see `Source.last_skipped`.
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
                sport_key=league_key,
                league_key=canonical,
                home_team=home,
                away_team=away,
                commence_time=commence,
                # Verbatim, per Section 3 - the connector records what the
                # provider said. Translating it is `canonical`'s job and
                # reporting an untranslatable one is `ingest`'s, so a status
                # nobody has mapped yet is loud rather than lost.
                provider_status=raw_event.get("status"),
                status=canonical_status(raw_event.get("status"))
                or EventStatus.SCHEDULED,
                provider_event_id=str(raw_event.get("id")) if raw_event.get("id") else None,
                provenance=provenance,
            )
        )

        markets = raw_event.get("markets") or {}
        for market_key, market in markets.items():
            if allowed_markets is not None and market_key not in allowed_markets:
                continue
            for submarket_key, submarket in (market.get("submarkets") or {}).items():
                for selection in submarket.get("selections") or []:
                    quote, reason = _build_quote(
                        event_key=event_key,
                        market_key=f"{market_key}/{submarket_key}",
                        selection=selection,
                        observed_at=seen,
                        provenance=provenance,
                    )
                    if quote is not None:
                        quotes.append(quote)
                    elif reason is not None and skipped is not None:
                        skipped[reason] += 1

    return events, quotes


def _iter_events(payload: Any):
    """Cloudbet returns events either directly or nested under
    categories -> competitions, depending on the endpoint."""
    if isinstance(payload, dict):
        if payload.get("markets") and payload.get("home"):
            yield payload  # a single-event payload
            return
        yield from payload.get("events") or []
        for category in payload.get("categories") or []:
            for competition in category.get("competitions") or []:
                yield from competition.get("events") or []


def _build_quote(
    *,
    event_key: str,
    market_key: str,
    selection: dict[str, Any],
    observed_at: datetime,
    provenance: Provenance,
) -> tuple[OddsQuote | None, str | None]:
    """The quote, and why there is none. `(None, None)` is a real market
    state (suspended); `(None, reason)` is something that should be counted."""
    if selection.get("status") != _TRADEABLE:
        # A suspended selection is a real market state, not a malformed one.
        # Counting it would bury the reasons that mean something under the one
        # that happens thousands of times a tick.
        return None, None
    outcome, price = selection.get("outcome"), selection.get("price")
    if not outcome or price is None:
        return None, "selection missing an outcome or a price"
    # Lay prices are a different instrument from back prices and must not be
    # blended with them; the side is kept in the market key.
    side = selection.get("side")
    if side and side != "BACK":
        market_key = f"{market_key}/{side.lower()}"
    try:
        return OddsQuote(
            event_key=event_key,
            market_key=market_key,
            outcome_name=outcome,
            decimal_odds=float(price),
            bookmaker_key=PROVIDER,
            observed_at=observed_at,
            point=_extract_point(selection.get("params")),
            provenance=provenance,
        ), None
    except (ValueError, TypeError):
        # A price that fails `OddsQuote`'s Section 22 sanity bounds - odds <=
        # 1.0, a naive timestamp. Dropping it is right; dropping it silently
        # is how a provider-side change becomes an empty board nobody queries.
        return None, "quote failed validation"


def _extract_point(params: Any) -> float | None:
    """Pull the numeric line out of 'handicap=-1.75' / 'total=2.5'."""
    if not isinstance(params, str) or "=" not in params:
        return None
    for part in params.split("&"):
        key, _, value = part.partition("=")
        if key in ("handicap", "total", "line"):
            try:
                return float(value)
            except ValueError:
                return None
    return None


def _team_name(team: Any) -> str | None:
    if isinstance(team, dict):
        return team.get("name")
    return team if isinstance(team, str) else None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None
