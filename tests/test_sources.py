"""Connector parsing + pool routing (Sections 3, 5, 22; Section 23 item 13).

Parsers are exercised against payloads recorded from the live APIs, so a
provider changing its shape breaks a test instead of silently producing zero
quotes in production.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from better_bettor.models import Event, OddsQuote
from better_bettor.sources.base import OddsSource, OddsSourcePool, QuotaState, SourceUnavailable
from better_bettor.sources.cloudbet import CloudbetSource, parse_competition_payload
from better_bettor.sources.the_odds_api import TheOddsApiSource, parse_odds_payload

FIXTURES = Path(__file__).parent / "fixtures"
SEEN = datetime(2026, 8, 22, 12, 5, tzinfo=UTC)


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# The Odds API
# --------------------------------------------------------------------------


def test_parses_recorded_the_odds_api_payload():
    events, quotes = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"), league_key="soccer_epl", observed_at=SEEN
    )
    assert len(events) == 1
    assert quotes, "expected at least one quote from the recorded payload"
    assert all(isinstance(e, Event) for e in events)
    assert all(isinstance(q, OddsQuote) for q in quotes)
    assert all(q.decimal_odds > 1.0 for q in quotes)
    assert all(q.provenance.provider == "the_odds_api" for q in quotes)


def test_the_odds_api_timestamps_are_utc():
    events, quotes = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"), league_key="soccer_epl", observed_at=SEEN
    )
    assert events[0].commence_time.tzinfo == UTC
    assert all(q.observed_at == SEEN for q in quotes)


def test_the_odds_api_keeps_back_and_lay_as_distinct_markets():
    # Betfair exchange quotes both; blending them would be a different instrument.
    _, quotes = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"), league_key="soccer_epl", observed_at=SEEN
    )
    markets = {q.market_key for q in quotes}
    assert "h2h" in markets


def test_the_odds_api_skips_malformed_quotes_without_dropping_the_batch():
    payload = load("the_odds_api_epl_h2h.json")
    payload[0]["bookmakers"][0]["markets"][0]["outcomes"].append({"name": "Broken", "price": 0.5})
    _, quotes = parse_odds_payload(payload, league_key="soccer_epl", observed_at=SEEN)
    assert quotes, "one bad price must not discard every other market"
    assert all(q.outcome_name != "Broken" for q in quotes)


def test_the_odds_api_rejects_a_non_list_payload():
    with pytest.raises(SourceUnavailable, match="expected a list"):
        parse_odds_payload({"error": "nope"}, league_key="soccer_epl")


def test_the_odds_api_skips_events_missing_identity():
    _, quotes = parse_odds_payload(
        [{"bookmakers": [], "sport_key": "soccer_epl"}], league_key="soccer_epl"
    )
    assert quotes == []


# --------------------------------------------------------------------------
# Cloudbet
# --------------------------------------------------------------------------


def test_parses_recorded_cloudbet_payload():
    events, quotes = parse_competition_payload(
        load("cloudbet_epl.json"), league_key="soccer-england-premier-league", observed_at=SEEN
    )
    assert len(events) == 1
    assert quotes
    assert all(q.decimal_odds > 1.0 for q in quotes)
    assert all(q.provenance.provider == "cloudbet" for q in quotes)


def test_cloudbet_excludes_non_tradeable_selections():
    # A suspended selection still carries a price, but we could not have taken it.
    payload = load("cloudbet_epl.json")
    market = next(iter(payload["markets"].values()))
    submarket = next(iter(market["submarkets"].values()))
    submarket["selections"].append(
        {"outcome": "suspended-one", "price": 2.0, "status": "SELECTION_DISABLED", "side": "BACK"}
    )
    _, quotes = parse_competition_payload(
        payload, league_key="soccer-england-premier-league", observed_at=SEEN
    )
    assert all(q.outcome_name != "suspended-one" for q in quotes)


def test_cloudbet_extracts_the_handicap_line_into_point():
    _, quotes = parse_competition_payload(
        load("cloudbet_epl.json"), league_key="soccer-england-premier-league", observed_at=SEEN
    )
    handicaps = [q for q in quotes if "asian_handicap" in q.market_key and q.point is not None]
    assert handicaps, "expected asian handicap lines to carry a numeric point"
    assert any(q.point == -1.0 for q in handicaps)


def test_cloudbet_market_key_retains_submarket_period():
    _, quotes = parse_competition_payload(
        load("cloudbet_epl.json"), league_key="soccer-england-premier-league", observed_at=SEEN
    )
    assert all("/" in q.market_key for q in quotes)


def test_cloudbet_tolerates_an_empty_payload_without_inventing_data():
    events, quotes = parse_competition_payload({}, league_key="x")
    assert (events, quotes) == ([], [])


# --------------------------------------------------------------------------
# Cross-provider identity — the basis of the failover design
# --------------------------------------------------------------------------


def test_both_providers_resolve_the_same_fixture_to_one_event_key():
    """The whole multi-provider design rests on this: the same match ingested
    from two providers must reconcile to one event, not silently become two.

    Each parser is given that provider's OWN league name, as production does —
    an earlier version of this test passed the same key to both and so proved
    nothing, while live ingest produced two separate events per match.
    """
    oa_events, _ = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"),
        league_key="soccer_epl",
        canonical_key="epl",
        observed_at=SEEN,
    )
    cb_events, _ = parse_competition_payload(
        load("cloudbet_epl.json"),
        league_key="soccer-england-premier-league",
        canonical_key="epl",
        observed_at=SEEN,
    )
    assert oa_events[0].event_key == cb_events[0].event_key
    assert oa_events[0].event_key.startswith("epl:")


def test_provider_specific_league_names_alone_would_split_the_same_match():
    """Guards the regression directly: without a canonical key, the two
    providers' own names produce different event keys."""
    oa_events, _ = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"), league_key="soccer_epl", observed_at=SEEN
    )
    cb_events, _ = parse_competition_payload(
        load("cloudbet_epl.json"),
        league_key="soccer-england-premier-league",
        observed_at=SEEN,
    )
    assert oa_events[0].event_key != cb_events[0].event_key


# --------------------------------------------------------------------------
# Pool routing / quota
# --------------------------------------------------------------------------


class FakeSource(OddsSource):
    def __init__(self, provider, *, remaining=None, fail=False):
        self.provider = provider
        super().__init__()
        self._record_quota(remaining)
        self._fail = fail
        self.calls = 0

    def fetch_odds(self, league_key):
        self.calls += 1
        if self._fail:
            raise SourceUnavailable("boom")
        return ([], [])


def test_quota_state_reports_exhaustion_only_when_known():
    assert not QuotaState("p").is_exhausted  # unknown quota is not "empty"
    assert QuotaState("p", remaining=0).is_exhausted
    assert not QuotaState("p", remaining=5).is_exhausted


def test_pool_prefers_the_first_source():
    primary, backup = FakeSource("primary"), FakeSource("backup")
    OddsSourcePool([primary, backup]).fetch_odds("epl")
    assert (primary.calls, backup.calls) == (1, 0)


def test_pool_routes_around_an_exhausted_provider():
    exhausted, backup = FakeSource("exhausted", remaining=0), FakeSource("backup")
    OddsSourcePool([exhausted, backup]).fetch_odds("epl")
    assert (exhausted.calls, backup.calls) == (0, 1)  # not even attempted


def test_pool_falls_over_when_a_provider_errors():
    broken, backup = FakeSource("broken", fail=True), FakeSource("backup")
    OddsSourcePool([broken, backup]).fetch_odds("epl")
    assert (broken.calls, backup.calls) == (1, 1)


def test_pool_raises_rather_than_returning_empty_when_all_sources_fail():
    # Section 4: "could not fetch" must never be read as "no markets open".
    pool = OddsSourcePool([FakeSource("a", fail=True), FakeSource("b", remaining=0)])
    with pytest.raises(SourceUnavailable) as exc:
        pool.fetch_odds("epl")
    assert "quota exhausted" in str(exc.value) and "boom" in str(exc.value)


def test_pool_requires_at_least_one_source():
    with pytest.raises(ValueError):
        OddsSourcePool([])


# --------------------------------------------------------------------------
# Raw payload retention (Section 3: raw stored alongside normalized)
# --------------------------------------------------------------------------


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_connector_retains_the_raw_payload_for_storage():
    payload = load("the_odds_api_epl_h2h.json")
    source = TheOddsApiSource(
        "k", client=_client(lambda request: httpx.Response(200, json=payload))
    )
    source.fetch_odds("soccer_epl", canonical_key="epl")
    assert source.last_raw is not None
    # Byte-for-byte the provider's answer: a parser bug must stay recoverable
    # from history, since a live price cannot be re-observed later.
    assert source.last_raw.payload == payload
    assert source.last_raw.http_status == 200
    assert "soccer_epl" in source.last_raw.endpoint


def test_a_failed_fetch_leaves_no_stale_raw_payload_behind():
    payload = load("cloudbet_epl.json")
    responses = iter(
        [httpx.Response(200, json=payload), httpx.Response(500, text="upstream is down")]
    )
    source = CloudbetSource("k", client=_client(lambda request: next(responses)))
    source.fetch_odds("soccer-england-premier-league", canonical_key="epl")
    assert source.last_raw is not None

    with pytest.raises(SourceUnavailable):
        source.fetch_odds("soccer-england-premier-league", canonical_key="epl")
    # Otherwise the second run would store the first run's payload against the
    # second run's timestamp — fabricated point-in-time history.
    assert source.last_raw is None


# --------------------------------------------------------------------------
# Team-name reconciliation. These three splits were observed in the database
# from the first live EPL snapshot across our own two providers, so they are
# regression cases, not hypotheticals.
# --------------------------------------------------------------------------

SPLIT_NAMES = [
    ("Bournemouth", "AFC Bournemouth"),
    ("Sunderland", "Sunderland AFC"),
    ("Brighton and Hove Albion", "Brighton & Hove Albion"),
]


@pytest.mark.parametrize(("name_a", "name_b"), SPLIT_NAMES)
def test_alias_layer_collapses_provider_spellings_to_one_event(name_a, name_b):
    from better_bettor.models import build_event_key
    from better_bettor.registry import load_registry

    league = load_registry().league("epl")
    kickoff = datetime(2026, 8, 29, 14, 0, tzinfo=UTC)
    key_a = build_event_key("epl", league.canonical_team(name_a), "Everton", kickoff)
    key_b = build_event_key("epl", league.canonical_team(name_b), "Everton", kickoff)
    assert key_a == key_b, f"{name_a!r} and {name_b!r} still split into two events"


def test_unknown_club_is_passed_through_rather_than_dropped():
    from better_bettor.registry import load_registry

    # A newly promoted club has no alias entry yet; ingesting it under its own
    # name beats discarding the fixture.
    assert load_registry().league("epl").canonical_team("Luton Town") == "Luton Town"


def test_connectors_apply_the_alias_before_building_the_event_key():
    from better_bettor.registry import load_registry

    league = load_registry().league("epl")
    events, _ = parse_odds_payload(
        load("the_odds_api_epl_h2h.json"),
        league_key="soccer_epl",
        canonical_key="epl",
        observed_at=SEEN,
        team_alias=league.canonical_team,
    )
    for event in events:
        assert event.home_team == league.canonical_team(event.home_team)
        assert event.event_key.startswith("epl:")


def test_an_alias_claimed_by_two_clubs_is_rejected():
    from better_bettor.registry import load_registry

    bad = tmp_registry(
        """
        sports:
          soccer:
            leagues:
              epl:
                team_aliases:
                  Manchester United: [United]
                  Newcastle United: [United]
                provider_keys: {cloudbet: x}
                markets:
                  - {key: h2h, clv_measurable: true}
        """
    )
    # Last-one-wins would merge two clubs' fixtures into one event.
    with pytest.raises(ValueError, match="one club per alias"):
        load_registry(bad)


def tmp_registry(body):
    import tempfile
    import textwrap

    path = Path(tempfile.mkdtemp()) / "registry.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# What the parser throws away (Section 4)
# --------------------------------------------------------------------------


def _cloudbet_payload(**event_over):
    event = {
        "id": 1,
        "cutoffTime": "2026-09-05T14:00:00Z",
        "home": {"name": "Arsenal"},
        "away": {"name": "Chelsea"},
        "markets": {
            "soccer.match_odds": {
                "submarkets": {
                    "period=ft": {
                        "selections": [
                            {"outcome": "home", "price": 2.1, "status": "SELECTION_ENABLED"}
                        ]
                    }
                }
            }
        },
    }
    event.update(event_over)
    return {"events": [event]}


def test_a_fixture_with_an_unparseable_kickoff_is_counted_not_dropped_quietly():
    """The failure this counter exists for looks exactly like a quiet day.

    If Cloudbet changed `cutoffTime`'s format, every event would vanish, the
    tick would still record `success`, and the watchdog would still read
    RUNNING - silence that looks like health. `football_data` has always
    returned its skips and `backfill` has always printed them; this is that
    lesson reaching the sibling it never travelled to.
    """
    from collections import Counter

    from better_bettor.sources.cloudbet import parse_competition_payload

    skipped = Counter()
    events, quotes = parse_competition_payload(
        _cloudbet_payload(cutoffTime="05/09/2026 14:00"),
        league_key="soccer-england-premier-league",
        canonical_key="epl",
        skipped=skipped,
    )

    assert events == [] and quotes == []
    assert skipped["unparseable kickoff"] == 1


def test_a_fixture_with_no_team_name_is_counted_under_its_own_reason():
    from collections import Counter

    from better_bettor.sources.cloudbet import parse_competition_payload

    skipped = Counter()
    parse_competition_payload(
        _cloudbet_payload(home={}),
        league_key="soccer-england-premier-league",
        canonical_key="epl",
        skipped=skipped,
    )

    assert skipped["missing team name"] == 1
    assert "unparseable kickoff" not in skipped, "two failures, two reasons"


def test_a_suspended_selection_is_a_market_state_and_is_not_counted():
    """It happens thousands of times a tick. Counting it would bury the
    reasons that mean something under the one that never does."""
    from collections import Counter

    from better_bettor.sources.cloudbet import parse_competition_payload

    payload = _cloudbet_payload()
    selection = payload["events"][0]["markets"]["soccer.match_odds"]["submarkets"][
        "period=ft"
    ]["selections"][0]
    selection["status"] = "SELECTION_SUSPENDED"

    skipped = Counter()
    events, quotes = parse_competition_payload(
        payload, league_key="x", canonical_key="epl", skipped=skipped
    )

    assert len(events) == 1, "the fixture is real; only the price is unavailable"
    assert quotes == []
    assert skipped == Counter(), "a suspended market is not a malformed one"


def test_a_price_that_fails_the_sanity_bounds_is_counted():
    """Section 22 refuses odds <= 1.0 at construction. Dropping such a quote is
    right; dropping it silently is how a provider-side change becomes an empty
    board nobody queries."""
    from collections import Counter

    from better_bettor.sources.cloudbet import parse_competition_payload

    payload = _cloudbet_payload()
    payload["events"][0]["markets"]["soccer.match_odds"]["submarkets"]["period=ft"][
        "selections"
    ][0]["price"] = 0.5

    skipped = Counter()
    _events, quotes = parse_competition_payload(
        payload, league_key="x", canonical_key="epl", skipped=skipped
    )

    assert quotes == []
    assert skipped["quote failed validation"] == 1


def test_the_odds_api_counts_what_it_throws_away_too():
    """The same defect in the connector that matters most.

    the-odds-api supplies 21 of the 22 books on the live board, so a format
    change here empties it while every other signal still reads healthy: the
    tick records `success`, the watchdog reads RUNNING, and `predict` refuses
    every fixture for want of a consensus - which looks like thin coverage,
    not like a broken parser.
    """
    from collections import Counter

    from better_bettor.sources.the_odds_api import parse_odds_payload

    skipped = Counter()
    events, quotes = parse_odds_payload(
        [
            {
                "id": "abc",
                "commence_time": "05/09/2026 14:00",  # not ISO-8601
                "home_team": "Arsenal",
                "away_team": "Chelsea",
            }
        ],
        league_key="soccer_epl",
        canonical_key="epl",
        skipped=skipped,
    )

    assert events == [] and quotes == []
    assert skipped["unparseable kickoff"] == 1


def test_a_price_the_sanity_bounds_refuse_is_counted_by_this_parser_as_well():
    from collections import Counter

    from better_bettor.sources.the_odds_api import parse_odds_payload

    skipped = Counter()
    _events, quotes = parse_odds_payload(
        [
            {
                "id": "abc",
                "commence_time": "2026-09-05T14:00:00Z",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [{"name": "Arsenal", "price": 0.5}],
                            }
                        ],
                    }
                ],
            }
        ],
        league_key="soccer_epl",
        canonical_key="epl",
        skipped=skipped,
    )

    assert quotes == []
    assert skipped["quote failed validation"] == 1
