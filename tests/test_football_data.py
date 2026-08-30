"""Football-Data.co.uk archive parsing (Sections 3, 9; Section 23 item 13).

The fixture is the head of the real 2023/24 Premier League file, plus two rows
appended by hand for cases the live head does not contain: a fixture with no
score, and a row in the older shape that publishes no kickoff time.
"""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from better_bettor.registry import load_registry
from better_bettor.sources import football_data
from better_bettor.sources.base import SourceUnavailable
from better_bettor.sources.football_data import (
    MARKET_1X2,
    MARKET_AH,
    MARKET_TOTALS,
    fetch_season,
    parse_csv,
    season_url,
)

FIXTURE = Path(__file__).parent / "fixtures" / "football_data_e0_2324.csv"
SEEN = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)
FIRST = "epl:2023-08-11:burnley:manchestercity"


@pytest.fixture(scope="module")
def archive():
    league = load_registry().league("epl")
    return parse_csv(
        FIXTURE.read_text(encoding="utf-8"),
        league_key="epl",
        team_alias=league.canonical_team,
        ingested_at=SEEN,
    )


def test_parses_results_from_the_recorded_file(archive):
    assert archive.results, "expected matches from the recorded file"
    first = archive.results[0]
    assert first.home_team == "Burnley"
    assert (first.home_goals, first.away_goals) == (0, 3)
    assert first.result == "A"


def test_kickoff_is_converted_from_uk_local_to_utc(archive):
    # 11/08/2023 20:00 is BST, so UTC is an hour earlier. Reading the file's
    # wall-clock as UTC would place the match an hour before it kicked off.
    first = archive.results[0]
    assert first.kickoff == datetime(2023, 8, 11, 19, 0, tzinfo=UTC)
    assert first.kickoff_is_exact is True


def test_a_row_without_a_published_time_is_flagged_not_guessed(archive):
    dated_only = [r for r in archive.results if not r.kickoff_is_exact]
    assert dated_only, "expected the legacy no-Time row"
    # Midnight UK local is a placeholder; the flag is what says so downstream.
    assert dated_only[0].kickoff.hour in (22, 23, 0)


def test_an_unplayed_fixture_is_skipped_with_a_reason_not_recorded_as_a_draw(archive):
    assert any("no full-time score" in reason for reason in archive.skipped)
    assert not any(
        r.home_team == "Arsenal" and r.home_goals == 0 and r.away_goals == 0
        for r in archive.results
    )


def test_team_names_are_resolved_to_the_registry_spelling(archive):
    # The publisher writes "Man City"; the live providers write it out in full,
    # and event_key is built from the name.
    assert FIRST in {r.event_key for r in archive.results}


def test_match_stats_travel_with_the_result(archive):
    stats = archive.results[0].stats
    assert stats["referee"] == "C Pawson"
    assert stats["home_shots"] == 6
    assert stats["away_shots_on_target"] == 8


def test_missing_stats_stay_missing_rather_than_becoming_zero(archive):
    legacy = next(r for r in archive.results if not r.kickoff_is_exact)
    assert "home_shots" not in legacy.stats


# --------------------------------------------------------------------------
# Odds
# --------------------------------------------------------------------------


def test_opening_and_closing_prices_are_both_captured(archive):
    pinnacle = [
        o
        for o in archive.odds
        if o.event_key == FIRST
        and o.bookmaker_key == "pinnacle"
        and o.market_key == MARKET_1X2
    ]
    assert {o.outcome_name for o in pinnacle} == {"Home", "Draw", "Away"}
    home = next(o for o in pinnacle if o.outcome_name == "Home")
    assert (home.open_odds, home.close_odds) == (8.58, 9.62)


def test_pinnacle_is_not_mis_mapped_across_markets(archive):
    # The publisher calls Pinnacle "PS" for 1X2 but "P" for totals and Asian
    # handicap. A pattern-derived mapping silently attributes the wrong book.
    totals = [
        o
        for o in archive.odds
        if o.event_key == FIRST
        and o.market_key == MARKET_TOTALS
        and o.bookmaker_key == "pinnacle"
        and o.outcome_name == "Over"
    ]
    assert len(totals) == 1
    assert totals[0].open_odds == 1.68
    assert totals[0].point == 2.5


def test_asian_handicap_carries_its_line(archive):
    ah = [o for o in archive.odds if o.market_key == MARKET_AH]
    assert ah, "expected Asian handicap rows"
    assert all(o.point is not None for o in ah)


def test_a_book_that_did_not_price_a_market_produces_no_row(archive):
    # Not a row of NULLs, which would be indistinguishable from a price we lost.
    assert all(o.open_odds is not None or o.close_odds is not None for o in archive.odds)


def test_every_recorded_price_clears_the_sanity_bound(archive):
    for o in archive.odds:
        assert o.open_odds is None or o.open_odds > 1.0
        assert o.close_odds is None or o.close_odds > 1.0


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------


def test_season_url_is_built_from_registry_codes():
    league = load_registry().league("epl")
    url = season_url("2324", league.provider_key("football_data_couk"))
    assert url.endswith("/mmz4281/2324/E0.csv")


def test_a_missing_league_season_raises_rather_than_returning_nothing():
    # A 404 means that league-season does not exist; an empty archive would read
    # downstream as "the season had no matches".
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    with pytest.raises(SourceUnavailable):
        fetch_season("9999", "E0", league_key="epl", client=client)


def test_fetch_returns_the_raw_csv_alongside_the_parsed_archive():
    text = FIXTURE.read_text(encoding="utf-8")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    archive, raw = fetch_season("2324", "E0", league_key="epl", client=client)
    assert raw == text
    assert archive.results


def test_a_zero_in_an_aggregate_column_is_absence_not_a_price():
    # The publisher writes 0 in the Max/Avg columns to mean "no price". Read as
    # a price it breaks the sanity bound; read as 0 odds it implies certainty
    # and an infinite payout. Encountered live in the 2021/22 E0 file, where it
    # aborted the whole season's parse.
    header = "Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,MaxH,MaxD,MaxA,MaxCH,MaxCD,MaxCA"
    row = "E0,11/08/2023,20:00,Burnley,Man City,0,3,8,5.5,1.33,0,0,0"
    archive = parse_csv(f"{header}\n{row}\n", league_key="epl")

    assert len(archive.results) == 1, "the row must still parse, not abort the file"
    home = next(o for o in archive.odds if o.outcome_name == "Home")
    assert home.open_odds == 8
    assert home.close_odds is None


# --------------------------------------------------------------------------
# A missing season is not an empty one (Section 4)
# --------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code, text, content_type="text/csv"):
        self.status_code = status_code
        self.text = text
        self.headers = {"content-type": content_type}


class _Client:
    def __init__(self, response):
        self._response = response

    def get(self, _url):
        return self._response


ERROR_PAGE = (
    '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01//EN">\n'
    "<html><head>\n<title>300 Multiple Choices</title>\n</head><body>\n"
    "<h1>Multiple Choices</h1>\nThe document name you requested could not be found.\n"
    "</body></html>\n"
)


def _fetch(response):
    return football_data.fetch_season(
        "2627", "D1", league_key="bundesliga", client=_Client(response)
    )


def test_a_300_is_an_unpublished_season_not_an_empty_one():
    """The real response, recorded 2026-08-26.

    football-data answers an unpublished season with HTTP 300 and an HTML body.
    The old guard was `>= 400`, so this parsed as a CSV, yielded zero matches,
    and the backfill reported success - a failure to observe collapsing into an
    observation of nothing, which would have left Bundesliga's whole season
    unsettleable while every report said the tick had worked.
    """
    with pytest.raises(football_data.SeasonNotPublished):
        _fetch(_Response(300, ERROR_PAGE, content_type="text/html"))


def test_a_404_is_the_same_third_state():
    with pytest.raises(football_data.SeasonNotPublished):
        _fetch(_Response(404, "Not Found", content_type="text/html"))


def test_a_200_that_is_not_a_csv_is_refused_rather_than_parsed_as_empty():
    """Status alone is not proof of a CSV. A body with no header the publisher
    would write is not an empty season - it is something else, and the parser
    would have called it zero matches."""
    with pytest.raises(SourceUnavailable, match="no recognisable CSV header"):
        _fetch(_Response(200, "<html>maintenance</html>", content_type="text/html"))


def test_a_real_csv_still_parses():
    """The guard must not refuse the thing it is guarding."""
    csv = (
        "Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n"
        "D1,15/08/2026,Bayern Munich,Stuttgart,3,1,H\n"
    )
    archive, raw = _fetch(_Response(200, csv))

    assert len(archive.results) == 1
    assert raw == csv


def test_a_server_error_stays_a_failure_not_a_missing_season():
    """A 500 is the provider being broken, which is not patience-worthy."""
    with pytest.raises(SourceUnavailable) as caught:
        _fetch(_Response(500, "boom", content_type="text/html"))

    assert not isinstance(caught.value, football_data.SeasonNotPublished)
