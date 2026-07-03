"""odds-api.io connector (Section 3).

The payload is a shape no other connector uses — markets as a list of named
blocks per book, lines as a list under each, prices as strings — so the parser
is tested against a recorded response rather than against the network.
"""

from datetime import UTC, datetime

import httpx
import pytest

from better_bettor.canonical import canonical_selection
from better_bettor.sources.base import SourceUnavailable
from better_bettor.sources.odds_api_io import OddsApiIoSource, parse_odds_payload

SEEN = datetime(2026, 8, 23, 13, 30, tzinfo=UTC)

PAYLOAD = {
    "id": 72221168,
    "home": "Manchester City",
    "away": "AFC Bournemouth",
    "date": "2026-08-23T13:00:00Z",
    "status": "live",
    "sport": {"name": "Football", "slug": "football"},
    "league": {"name": "England - Premier League", "slug": "england-premier-league"},
    "bookmakers": {
        "1xbet": [
            {
                "name": "ML",
                "updatedAt": "2026-08-23T13:23:45.009Z",
                "odds": [{"home": "1.464", "draw": "4.44", "away": "8.18"}],
            },
            {
                "name": "Spread",
                "updatedAt": "2026-08-23T13:23:45.009Z",
                "odds": [{"hdp": -1, "home": "1.712", "away": "2.235"}],
            },
            {
                "name": "Totals",
                "updatedAt": "2026-08-23T13:23:45.009Z",
                "odds": [
                    {"hdp": 2.5, "over": "1.784", "under": "2.13"},
                    {"hdp": 3.5, "over": "2.832", "under": "1.45"},
                ],
            },
        ]
    },
}


def parsed(payload=None):
    return parse_odds_payload(
        [payload or PAYLOAD], league_key="england-premier-league",
        canonical_key="epl", observed_at=SEEN,
    )


def test_the_event_key_is_built_from_the_canonical_league_not_the_providers():
    events, _ = parsed()
    assert events[0].event_key == "epl:2026-08-23:manchestercity:afcbournemouth"
    assert events[0].league_key == "epl"


def test_prices_arrive_as_strings_and_are_stored_as_numbers():
    _, quotes = parsed()
    home = next(q for q in quotes if q.market_key == "ML" and q.outcome_name == "home")
    assert home.decimal_odds == 1.464
    assert isinstance(home.decimal_odds, float)


def test_every_total_line_is_kept_with_its_own_point():
    _, quotes = parsed()
    totals = {(q.point, q.outcome_name): q.decimal_odds
              for q in quotes if q.market_key == "Totals"}
    assert totals[(2.5, "over")] == 1.784
    assert totals[(3.5, "under")] == 1.45


def test_a_market_we_do_not_model_is_omitted_rather_than_given_a_made_up_key():
    _, quotes = parsed()
    assert {q.market_key for q in quotes} == {"ML", "Totals"}, (
        "a Spread price with an invented market key would sit in the store "
        "with nothing able to settle it"
    )


def test_the_providers_own_market_names_survive_into_storage():
    """The connector records what the provider said; canonical.py translates."""
    _, quotes = parsed()
    ml = next(q for q in quotes if q.market_key == "ML")
    assert canonical_selection(
        market_key=ml.market_key, outcome_name=ml.outcome_name,
        home_team="Manchester City", away_team="AFC Bournemouth",
    ) == ("h2h", "Home")


def test_the_totals_line_translates_only_at_the_modelled_point():
    _, quotes = parsed()
    at_25 = next(q for q in quotes if q.market_key == "Totals" and q.point == 2.5)
    at_35 = next(q for q in quotes if q.market_key == "Totals" and q.point == 3.5)
    assert canonical_selection(
        market_key="Totals", outcome_name=at_25.outcome_name,
        home_team="a", away_team="b", point=at_25.point,
    ) == ("totals", "Over")
    assert canonical_selection(
        market_key="Totals", outcome_name=at_35.outcome_name,
        home_team="a", away_team="b", point=at_35.point,
    ) is None


def test_an_event_with_no_identifiable_fixture_is_skipped_not_guessed():
    events, quotes = parsed({**PAYLOAD, "home": None})
    assert events == [] and quotes == []


def test_a_missing_price_is_omitted_rather_than_zeroed():
    payload = {**PAYLOAD, "bookmakers": {"1xbet": [
        {"name": "ML", "odds": [{"home": "1.9", "draw": None, "away": "4.0"}]}
    ]}}
    _, quotes = parsed(payload)
    assert {q.outcome_name for q in quotes} == {"home", "away"}


def test_more_than_two_bookmakers_is_refused_with_the_plan_limit_named():
    with pytest.raises(ValueError, match="at most 2 bookmakers"):
        OddsApiIoSource("k", bookmakers=("1xbet", "888Sport", "20Bet"))


def test_a_plan_refusal_is_unavailable_not_an_empty_market():
    """403 means 'you may not see this book', which is not 'this book has no
    price'. Section 4: a failure to observe is never an observation."""
    def handler(request):
        return httpx.Response(403, json={"error": "sharp book, paid plans only"})

    source = OddsApiIoSource(
        "k", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(SourceUnavailable, match="403"):
        source.fetch_odds("england-premier-league")


def test_the_hourly_quota_is_read_from_the_response_not_assumed():
    def handler(request):
        return httpx.Response(
            200, json=[], headers={"x-ratelimit-remaining": "71", "x-ratelimit-limit": "100"}
        )

    source = OddsApiIoSource(
        "k", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    source.fetch_odds("england-premier-league")
    assert source.quota.remaining == 71
    assert source.quota.limit == 100
    assert source.is_available


def test_settled_fixtures_are_not_queried_for_odds():
    """Each odds call costs one of a hundred hourly requests; spending one to be
    told a finished match has no price is the budget leaking."""
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "/events" in request.url.path:
            return httpx.Response(200, json=[
                {"id": 1, "status": "settled"},
                {"id": 2, "status": "live"},
            ])
        return httpx.Response(200, json=PAYLOAD)

    source = OddsApiIoSource(
        "k", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    source.fetch_odds("england-premier-league")
    odds_calls = [c for c in calls if "/odds" in c]
    assert len(odds_calls) == 1
    assert "eventId=2" in odds_calls[0]


def test_this_connector_counts_its_skips_too_though_nothing_runs_it():
    """It is out of `odds_providers` today and one registry line from
    returning. Adding the counter only to the two connectors that run is
    exactly how the gap comes back with it - the same reasoning that let
    `migrate`'s market list ship missing this provider's two spellings.
    """
    from collections import Counter

    skipped = Counter()
    events, quotes = parse_odds_payload(
        [{"date": "05/09/2026", "home": "Arsenal", "away": "Chelsea"}],
        league_key="epl",
        canonical_key="epl",
        skipped=skipped,
    )

    assert events == [] and quotes == []
    assert skipped["unparseable kickoff"] == 1
