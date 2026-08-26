"""API-FOOTBALL connector (Section 3 `NewsSource`) - team news, not prices.

The first non-odds connector, and the first whose plan limits change what it can
be *used for* rather than only how often. Established by probing on 2026-08-23,
not by reading the pricing page:

  - Free plan, **100 requests per day**, active to 2027-08-22.
  - `/leagues` advertises seasons 2019-2026.
  - `/injuries` serves **2022-2024 only**. 2025 and 2026 are refused with
    "Free plans do not have access to this season, try from 2022 to 2024".

**The season list and the data endpoints disagree, and the data endpoints win.**
Trusting the first is how a connector gets built that returns nothing in
production for reasons nobody can find, so `fetch_team_news` refuses an
out-of-plan season up front and names the seasons it can serve.

The consequence, stated plainly: on this plan **this connector cannot supply a
live signal**. Phase A/B fixtures are 2025/26. What it can do is answer whether
team news is worth having at all, on 2022-2024, against `blend` - and that is
the question deciding whether a paid plan is worth buying.

Everything here lands as UNCONFIRMED (Section 4). A connector records what a
provider said; it never promotes a claim to fact.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from better_bettor.models import (
    Availability,
    Confirmation,
    Provenance,
    SourceKind,
    TeamNewsItem,
    build_event_key,
)
from better_bettor.sources.base import NewsSource, SourceUnavailable

BASE_URL = "https://v3.football.api-sports.io"
PROVIDER = "api_football"

# What the FREE plan serves, established by probing. A fact about this plan
# rather than a policy, so if the plan changes this constant is the one edit.
FREE_PLAN_SEASONS = range(2022, 2025)

# The limit that actually bites, and it is NOT the daily one. 100/day is
# generous for a season-at-a-time connector; 10/minute is not, and it is
# enforced hard — a burst does not queue, it fails, and the failure arrives as
# HTTP 200 with `errors.rateLimit` in the body like every other refusal here.
#
# Enforced in the CONNECTOR rather than left to callers, because the caller that
# gets it wrong is the one making a hundred calls in a loop. A first attempt at
# that loop slept between league-seasons instead of between requests, so it sent
# them two at a time and lost 19 of 27 league-seasons to the limit.
FREE_PLAN_REQUESTS_PER_MINUTE = 10
_MIN_REQUEST_INTERVAL = 60.0 / FREE_PLAN_REQUESTS_PER_MINUTE

# The provider's own words for how doubtful a player is. "Missing Fixture" is a
# confirmed absence; "Questionable" is not. Mapping both to one bucket would
# discard the distinction the market itself trades on.
_AVAILABILITY = {
    "missing fixture": Availability.OUT,
    "questionable": Availability.DOUBTFUL,
}


class SeasonNotInPlan(SourceUnavailable):
    """The plan cannot serve this season.

    A subclass of SourceUnavailable rather than an empty result, because
    Section 4's rule is the whole point here: "the plan refuses this season" and
    "no players were injured" must never arrive as the same answer.
    """


class RateLimited(SourceUnavailable):
    """The per-minute limit was hit.

    Distinct from SeasonNotInPlan because the remedy differs: this one succeeds
    if you wait, and a caller needs to tell "come back in a minute" from "never".
    """


class ApiFootballSource(NewsSource):
    provider = PROVIDER

    def __init__(
        self,
        api_key: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
        allowed_seasons: range = FREE_PLAN_SEASONS,
        min_request_interval: float = _MIN_REQUEST_INTERVAL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__()
        if not api_key:
            raise ValueError("api_football requires an API key")
        self._api_key = api_key
        self._allowed_seasons = allowed_seasons
        self._min_request_interval = min_request_interval
        # Injectable so the tests can assert the pacing without waiting for it.
        self._sleep = sleep
        self._last_request_at: float | None = None
        self._client = client or httpx.Client(timeout=timeout)

    def _pace(self) -> None:
        """Wait long enough that this request cannot breach the per-minute limit.

        Section 2 requires respecting rate limits, and Section 22 requires
        budgeting them rather than discovering them by being cut off. Sleeping
        BEFORE the request rather than after means the interval is honoured even
        when a caller interleaves other work between calls.
        """
        now = time.monotonic()
        if self._last_request_at is not None:
            wait = self._min_request_interval - (now - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = time.monotonic()

    def fetch_team_news(
        self,
        provider_league_id: int,
        season: int,
        *,
        canonical_key: str,
        team_alias: Callable[[str], str] | None = None,
    ) -> list[TeamNewsItem]:
        """Every recorded absence for one league-season.

        One request covers a whole season, which matters against a 100/day
        budget: nine leagues across three seasons is 27 requests, not 27 x 380.

        `canonical_key` is the registry's league key and is what `event_key` is
        built from. Keying on the provider's numeric id would split one fixture
        into one event per provider and defeat every join downstream - the same
        rule the odds connectors follow.
        """
        self.last_raw = None
        if season not in self._allowed_seasons:
            raise SeasonNotInPlan(
                f"season {season} is outside this plan, which serves "
                f"{self._allowed_seasons.start}-{self._allowed_seasons.stop - 1}. "
                "This is a plan limit, not an absence of injuries."
            )

        # TWO calls, and the second is not optional. `/injuries` names only the
        # affected team - there is no opponent anywhere in the payload - so the
        # fixture listing is the only honest source for the other side of the
        # match. Guessing it would key an absence to a fixture that never
        # happened, which is worse than dropping the record. Two requests per
        # league-season is 54 for nine leagues over three seasons, inside a
        # 100/day budget.
        injuries = self._get(
            "/injuries", {"league": provider_league_id, "season": season}
        )
        fixtures = self._get(
            "/fixtures", {"league": provider_league_id, "season": season}
        )
        self._record_raw(
            f"{BASE_URL}/injuries+fixtures",
            {"injuries": injuries, "fixtures": fixtures},
            200,
        )
        return parse_team_news(
            injuries,
            fixture_index=index_fixtures(fixtures),
            canonical_key=canonical_key,
            team_alias=team_alias,
        )

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        self._pace()
        try:
            response = self._client.get(
                f"{BASE_URL}{path}",
                params=params,
                headers={"x-apisports-key": self._api_key},
            )
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"request failed: {exc}") from exc

        if response.status_code != 200:
            raise SourceUnavailable(f"{path} returned HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceUnavailable(f"{path} returned non-JSON") from exc

        # This provider answers 200 with the refusal in the BODY. A connector
        # that only checks the status code reads a plan rejection as an empty
        # league, which is the exact confusion Section 4 forbids.
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            message = (
                errors
                if isinstance(errors, str)
                else "; ".join(f"{k}: {v}" for k, v in dict(errors).items())
            )
            lowered = str(errors).lower()
            if "plan" in lowered:
                raise SeasonNotInPlan(f"{path} refused by plan: {message}")
            if "ratelimit" in lowered or "rate limit" in lowered:
                # Distinct from a plan refusal because the remedy is different:
                # this one succeeds if you simply wait, and the caller needs to
                # be able to tell "come back in a minute" from "never".
                raise RateLimited(f"{path} rate limited: {message}")
            raise SourceUnavailable(f"{path} returned errors: {message}")

        self._record_quota(*_quota_from(response.headers))
        return payload


def _quota_from(headers: Any) -> tuple[int | None, int | None]:
    """Remaining and daily limit, or (None, None) when unadvertised.

    None rather than a guess: QuotaState treats an unknown remaining as unknown
    rather than as unlimited, and inventing a number here would defeat that.
    """
    try:
        remaining = int(headers["x-ratelimit-requests-remaining"])
        limit = int(headers["x-ratelimit-requests-limit"])
    except (KeyError, TypeError, ValueError):
        return None, None
    return remaining, limit


def index_fixtures(payload: Any) -> dict[int, tuple[str, str, datetime]]:
    """`fixture id -> (home, away, kickoff)` from a `/fixtures` payload.

    The join key between an injury and a match. Rows without an id, both team
    names and a parseable date are omitted, so a lookup miss downstream means
    "this fixture was not usably listed" rather than "these teams are unknown".
    """
    rows = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise SourceUnavailable(
            f"expected a list under 'response', got {type(rows).__name__}"
        )

    index: dict[int, tuple[str, str, datetime]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        fixture = row.get("fixture") or {}
        teams = row.get("teams") or {}
        fixture_id = fixture.get("id")
        home = ((teams.get("home") or {}).get("name") or "").strip()
        away = ((teams.get("away") or {}).get("name") or "").strip()
        kickoff = _parse_utc(fixture.get("date"))
        if not isinstance(fixture_id, int) or not home or not away or kickoff is None:
            continue
        index[fixture_id] = (home, away, kickoff)
    return index


def parse_team_news(
    payload: Any,
    *,
    fixture_index: dict[int, tuple[str, str, datetime]],
    canonical_key: str,
    team_alias: Callable[[str], str] | None = None,
    now: datetime | None = None,
) -> list[TeamNewsItem]:
    """Normalize an `/injuries` payload. Pure, so it is testable from a fixture.

    Rows whose fixture is not in `fixture_index`, or that name no team or
    player, are SKIPPED rather than filled in. `/injuries` carries no opponent
    at all, so without the index there is no honest event_key - and an absence
    keyed to the wrong match is worse than one that was dropped.
    """
    now = now or datetime.now(UTC)
    rows = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise SourceUnavailable(
            f"expected a list under 'response', got {type(rows).__name__}"
        )

    alias = team_alias or (lambda name: name)
    provenance = Provenance(
        provider=PROVIDER,
        kind=SourceKind.NEWS,
        ingested_at=now,
        # Section 4: a connector never promotes its own claim. Team news is a
        # report until the validation layer corroborates it, and an injury
        # listing is exactly the kind of report that turns out to be wrong.
        confirmation=Confirmation.UNCONFIRMED,
    )

    items: list[TeamNewsItem] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        fixture = row.get("fixture") or {}
        team = row.get("team") or {}
        player = row.get("player") or {}

        listed = fixture_index.get(fixture.get("id"))
        team_name = (team.get("name") or "").strip()
        player_name = (player.get("name") or "").strip()
        if listed is None or not team_name or not player_name:
            continue
        home, away, kickoff = listed

        items.append(
            TeamNewsItem(
                event_key=build_event_key(
                    canonical_key, alias(home), alias(away), kickoff
                ),
                league_key=canonical_key,
                team=alias(team_name),
                player=player_name,
                availability=_AVAILABILITY.get(
                    str(player.get("type") or "").strip().lower(),
                    Availability.DOUBTFUL,
                ),
                reason=(player.get("reason") or None),
                # The provider gives no observation time for the report itself,
                # only the fixture it concerns. The fixture's kickoff is the
                # LATEST moment the information could have been known, and
                # flagging it inexact is what stops a "known before the opening
                # price" test being run on a record that cannot support one.
                observed_at=kickoff,
                observed_at_is_exact=False,
                provenance=provenance,
            )
        )
    return items


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # A naive timestamp is not assumed to be UTC. The provider labels its dates
    # with an offset; one arriving without a tzinfo means the shape changed, and
    # guessing a zone would silently shift a kickoff by hours.
    return None if parsed.tzinfo is None else parsed.astimezone(UTC)
