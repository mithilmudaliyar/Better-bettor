"""API-FOOTBALL connector (Section 3 NewsSource, Section 4 trust).

The fixtures are real trimmed payloads, because the two things most likely to be
wrong here are the shape of what the provider sends and the shape of what the
plan refuses - and neither can be checked against a payload written from memory.

The refusal case gets the most attention. This provider answers **HTTP 200 with
the rejection in the body**, so a connector that trusts the status code reads
"your plan cannot see this season" as "nobody was injured".
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from better_bettor.models import Availability, Confirmation
from better_bettor.sources.api_football import (
    FREE_PLAN_REQUESTS_PER_MINUTE,
    FREE_PLAN_SEASONS,
    ApiFootballSource,
    RateLimited,
    SeasonNotInPlan,
    index_fixtures,
    parse_team_news,
)
from better_bettor.sources.base import SourceUnavailable

FIXTURES = Path(__file__).parent / "fixtures"


def payload(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def injuries():
    return payload("api_football_injuries_epl_2023.json")


@pytest.fixture
def fixtures():
    return payload("api_football_fixtures_epl_2023.json")


def source_returning(*responses, headers=None, slept=None):
    """A connector wired to a transport that replays canned responses.

    `slept` collects the pacing waits, so the rate limiter can be asserted
    without a test that actually takes six seconds.
    """
    queue = list(responses)

    def handler(_request):
        status, body = queue.pop(0)
        return httpx.Response(status, json=body, headers=headers or {})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ApiFootballSource(
        "test-key",
        client=client,
        sleep=(slept.append if slept is not None else lambda _s: None),
    )


# --------------------------------------------------------------------------
# Parsing what the provider actually sends
# --------------------------------------------------------------------------


def test_the_fixture_index_is_keyed_by_fixture_id(fixtures):
    index = index_fixtures(fixtures)
    assert 1035037 in index
    home, away, kickoff = index[1035037]
    assert (home, away) == ("Burnley", "Manchester City")
    assert kickoff == datetime(2023, 8, 11, 19, 0, tzinfo=UTC)


def test_an_absence_is_keyed_to_the_fixture_it_belongs_to(injuries, fixtures):
    items = parse_team_news(
        injuries, fixture_index=index_fixtures(fixtures), canonical_key="epl"
    )
    assert len(items) == 2
    burnley = next(i for i in items if i.team == "Burnley")
    # The archive's key format exactly, so the join needs no translation.
    assert burnley.event_key == "epl:2023-08-11:burnley:manchestercity"
    assert burnley.player == "M. Obafemi"
    assert burnley.reason == "Thigh Injury"


def test_the_providers_two_words_map_to_different_availabilities(injuries, fixtures):
    # "Missing Fixture" is a confirmed absence and "Questionable" is not.
    # Collapsing them loses the distinction the market itself trades on.
    items = parse_team_news(
        injuries, fixture_index=index_fixtures(fixtures), canonical_key="epl"
    )
    by_team = {i.team: i.availability for i in items}
    assert by_team["Burnley"] is Availability.OUT
    assert by_team["Arsenal"] is Availability.DOUBTFUL


def test_team_names_go_through_the_alias_map_before_the_key_is_built(
    injuries, fixtures
):
    items = parse_team_news(
        injuries,
        fixture_index=index_fixtures(fixtures),
        canonical_key="epl",
        team_alias=lambda name: "Fc " + name,
    )
    assert any(i.event_key.startswith("epl:2023-08-11:fcburnley:") for i in items)


def test_everything_arrives_unconfirmed(injuries, fixtures):
    # Section 4: a connector records a claim, it never promotes one. An injury
    # listing is exactly the kind of report that turns out to be wrong.
    items = parse_team_news(
        injuries, fixture_index=index_fixtures(fixtures), canonical_key="epl"
    )
    assert all(i.provenance.confirmation is Confirmation.UNCONFIRMED for i in items)


def test_the_observation_time_is_flagged_inexact(injuries, fixtures):
    """The provider gives no time for the REPORT, only for the fixture.

    Kickoff is the latest moment the information could have been known. Any
    "was this known before the opening price" test on such a record is unsound,
    and this flag is what makes that checkable rather than assumed.
    """
    items = parse_team_news(
        injuries, fixture_index=index_fixtures(fixtures), canonical_key="epl"
    )
    assert all(not i.observed_at_is_exact for i in items)
    assert all(i.observed_at.tzinfo is not None for i in items)


# --------------------------------------------------------------------------
# What is dropped, and why dropping beats guessing
# --------------------------------------------------------------------------


def test_an_injury_whose_fixture_is_not_listed_is_dropped(injuries):
    # /injuries carries the affected team and NO opponent, so without the
    # fixture listing there is no honest event_key. A record keyed to the wrong
    # match is worse than one that was dropped.
    items = parse_team_news(injuries, fixture_index={}, canonical_key="epl")
    assert items == []


def test_a_fixture_missing_a_side_is_left_out_of_the_index():
    half = {
        "response": [
            {
                "fixture": {"id": 1, "date": "2023-08-11T19:00:00+00:00"},
                "teams": {"home": {"name": "Burnley"}, "away": {}},
            }
        ]
    }
    assert index_fixtures(half) == {}


def test_a_naive_timestamp_is_refused_rather_than_assumed_to_be_utc():
    # Guessing a zone silently shifts a kickoff by hours, and the event_key is
    # built from the date.
    naive = {
        "response": [
            {
                "fixture": {"id": 1, "date": "2023-08-11T19:00:00"},
                "teams": {"home": {"name": "Burnley"}, "away": {"name": "Man City"}},
            }
        ]
    }
    assert index_fixtures(naive) == {}


def test_a_payload_without_a_response_list_is_an_error_not_an_empty_result():
    with pytest.raises(SourceUnavailable):
        parse_team_news({"response": None}, fixture_index={}, canonical_key="epl")
    with pytest.raises(SourceUnavailable):
        index_fixtures({"response": "nope"})


# --------------------------------------------------------------------------
# The plan limit, which is the part most likely to be read as "no injuries"
# --------------------------------------------------------------------------


def test_a_season_outside_the_plan_is_refused_before_a_request_is_spent():
    source = source_returning()  # any request would IndexError
    with pytest.raises(SeasonNotInPlan) as excinfo:
        source.fetch_team_news(39, 2026, canonical_key="epl")
    assert "2022-2024" in str(excinfo.value)
    assert "not an absence of injuries" in str(excinfo.value)


def test_the_plan_refusal_arrives_as_http_200_and_is_still_an_error():
    # The real failure mode: status 200, rejection in the body. A connector
    # checking only the status code reports an empty league.
    refusal = {
        "errors": {
            "plan": "Free plans do not have access to this season, "
            "try from 2022 to 2024."
        },
        "response": [],
    }
    source = source_returning((200, refusal))
    with pytest.raises(SeasonNotInPlan):
        source.fetch_team_news(39, 2023, canonical_key="epl")


def test_a_non_plan_error_in_the_body_is_also_an_error():
    source = source_returning((200, {"errors": {"token": "invalid"}, "response": []}))
    with pytest.raises(SourceUnavailable) as excinfo:
        source.fetch_team_news(39, 2023, canonical_key="epl")
    assert not isinstance(excinfo.value, SeasonNotInPlan)


def test_a_non_200_is_an_error_rather_than_an_empty_league():
    source = source_returning((500, {"response": []}))
    with pytest.raises(SourceUnavailable):
        source.fetch_team_news(39, 2023, canonical_key="epl")


def test_the_allowed_seasons_are_the_ones_the_free_plan_was_measured_to_serve():
    # Probed on 2026-08-23: 2023 works, 2025 and 2026 are refused.
    assert list(FREE_PLAN_SEASONS) == [2022, 2023, 2024]


# --------------------------------------------------------------------------
# The limit that actually bites
# --------------------------------------------------------------------------


def test_the_connector_paces_itself_between_requests(injuries, fixtures):
    """10/minute is the binding limit, not 100/day, and the connector enforces it.

    Left to callers, the one that gets it wrong is the one making a hundred
    calls in a loop. A first attempt slept between league-seasons rather than
    between requests, sent them two at a time, and lost 19 of 27 league-seasons.
    """
    slept = []
    source = source_returning((200, injuries), (200, fixtures), slept=slept)
    source.fetch_team_news(39, 2023, canonical_key="epl")

    # Two requests, so exactly one gap - and it must cover the interval.
    assert len(slept) == 1
    assert slept[0] == pytest.approx(60.0 / FREE_PLAN_REQUESTS_PER_MINUTE, rel=0.05)


def test_the_first_request_is_not_delayed(injuries, fixtures):
    slept = []
    source = source_returning((200, injuries), (200, fixtures), slept=slept)
    source.fetch_team_news(39, 2023, canonical_key="epl")
    # One gap for two requests means nothing was waited for before the first.
    assert len(slept) == 1


def test_a_rate_limit_is_distinguished_from_a_plan_refusal():
    # Both arrive as HTTP 200 with the refusal in the body, and they call for
    # opposite responses: wait a minute, versus never try again.
    limited = {
        "errors": {"rateLimit": "Too many requests. Your rate limit is 10 "
                                "requests per minute."},
        "response": [],
    }
    source = source_returning((200, limited))
    with pytest.raises(RateLimited) as excinfo:
        source.fetch_team_news(39, 2023, canonical_key="epl")
    assert not isinstance(excinfo.value, SeasonNotInPlan)
    assert isinstance(excinfo.value, SourceUnavailable)


# --------------------------------------------------------------------------
# Quota and raw capture
# --------------------------------------------------------------------------


def test_quota_is_read_from_the_response_headers(injuries, fixtures):
    source = source_returning(
        (200, injuries),
        (200, fixtures),
        headers={
            "x-ratelimit-requests-remaining": "88",
            "x-ratelimit-requests-limit": "100",
        },
    )
    source.fetch_team_news(39, 2023, canonical_key="epl")
    assert source.quota.remaining == 88
    assert source.quota.limit == 100


def test_an_unadvertised_quota_is_unknown_rather_than_unlimited(injuries, fixtures):
    source = source_returning((200, injuries), (200, fixtures))
    source.fetch_team_news(39, 2023, canonical_key="epl")
    assert source.quota.remaining is None
    assert source.is_available


def test_both_payloads_are_kept_as_one_raw_record(injuries, fixtures):
    # They were fetched together and only mean anything together - the join
    # needs both, so storing them apart would make the parse irreproducible.
    source = source_returning((200, injuries), (200, fixtures))
    items = source.fetch_team_news(39, 2023, canonical_key="epl")
    assert len(items) == 2
    assert source.last_raw is not None
    assert set(source.last_raw.payload) == {"injuries", "fixtures"}


def test_a_failed_fetch_does_not_leave_a_previous_raw_payload_behind(
    injuries, fixtures
):
    source = source_returning((200, injuries), (200, fixtures))
    source.fetch_team_news(39, 2023, canonical_key="epl")
    assert source.last_raw is not None

    with pytest.raises(SeasonNotInPlan):
        source.fetch_team_news(39, 2030, canonical_key="epl")
    # Otherwise a stale payload gets stored against a fetch that never happened.
    assert source.last_raw is None


def test_a_connector_without_a_key_refuses_to_exist():
    with pytest.raises(ValueError, match="API key"):
        ApiFootballSource("")
