"""Live vocabulary -> archive vocabulary (Section 6).

The failure this guards against is silent: a mis-mapped outcome does not raise,
it prices the wrong side of a match. So the tests assert on the identity of the
translation, not merely that something came back.
"""

from datetime import UTC, datetime

import pytest

from better_bettor.canonical import board_from_rows, canonical_selection

HOME, AWAY = "Manchester City", "Everton"
T0 = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
T1 = datetime(2026, 8, 20, 18, 0, tzinfo=UTC)


def selection(market_key, outcome_name, point=None):
    return canonical_selection(
        market_key=market_key,
        outcome_name=outcome_name,
        home_team=HOME,
        away_team=AWAY,
        point=point,
    )


@pytest.mark.parametrize(
    ("market_key", "outcome_name", "expected"),
    [
        ("h2h", "Manchester City", ("h2h", "Home")),
        ("h2h", "Everton", ("h2h", "Away")),
        ("h2h", "Draw", ("h2h", "Draw")),
        ("soccer.match_odds/period=ft", "home", ("h2h", "Home")),
        ("soccer.match_odds/period=ft", "draw", ("h2h", "Draw")),
        ("soccer.match_odds/period=ft", "away", ("h2h", "Away")),
    ],
)
def test_match_odds_translate_from_both_provider_vocabularies(
    market_key, outcome_name, expected
):
    assert selection(market_key, outcome_name) == expected


def test_a_club_name_maps_to_the_side_it_is_playing_on():
    """The same club is the home outcome in one fixture and the away outcome in
    the next, so the mapping cannot be a static table of team names."""
    reversed_fixture = canonical_selection(
        market_key="h2h",
        outcome_name="Manchester City",
        home_team=AWAY,
        away_team=HOME,
    )
    assert reversed_fixture == ("h2h", "Away")


def test_punctuation_and_spacing_do_not_break_the_team_match():
    assert (
        canonical_selection(
            market_key="h2h",
            outcome_name="nott'm forest",
            home_team="Nottingham Forest",
            away_team=AWAY,
        )
        is None
    ), "alias resolution belongs to the registry, not here — this must not guess"


def test_totals_only_translate_at_the_line_that_was_modelled():
    assert selection("totals", "Over", point=2.5) == ("totals", "Over")
    # A 3.5 quote is a different question, not a cheap 2.5 quote.
    assert selection("totals", "Over", point=3.5) is None
    assert selection("totals", "Over", point=None) is None


def test_cloudbets_totals_market_translates_at_2_5_and_nowhere_else():
    """Added 2026-08-24 once real payloads carried it, per the module's rule.

    Its absence was not cosmetic. Cloudbet was one of only three books pricing
    totals on the live board, and the three-book consensus minimum meant that
    with its quotes untranslated the count sat at two - so the live loop
    declined to predict a single totals outcome, for any league, from the day
    the market was modelled. A missing alias read as a market with no liquidity.
    """
    assert selection("soccer.total_goals/period=ft", "over", point=2.5) == (
        "totals",
        "Over",
    )
    # Cloudbet quotes 1.25 upward on the same key. Only one line is our market.
    assert selection("soccer.total_goals/period=ft", "over", point=1.75) is None
    assert selection("soccer.total_goals/period=ft", "under", point=3.5) is None


def test_an_unknown_market_returns_none_rather_than_a_guess():
    assert selection("soccer.anytime_goalscorer/period=ft", "Haaland") is None
    assert selection("h2h", "Liverpool") is None


def test_board_keeps_the_latest_price_per_book_and_outcome():
    rows = [
        ("pinnacle", "h2h", "Manchester City", None, 1.80, T0),
        ("pinnacle", "h2h", "Manchester City", None, 1.75, T1),
        ("pinnacle", "h2h", "Everton", None, 4.50, T0),
        ("bet365", "h2h", "Manchester City", None, 1.83, T0),
    ]
    board, unmapped = board_from_rows(rows, home_team=HOME, away_team=AWAY)
    assert unmapped == 0
    assert board["pinnacle"]["Home"]["open"] == 1.75
    assert board["pinnacle"]["Away"]["open"] == 4.50
    assert board["bet365"]["Home"]["open"] == 1.83


def test_an_out_of_order_older_tick_does_not_overwrite_a_newer_one():
    rows = [
        ("pinnacle", "h2h", "Draw", None, 3.60, T1),
        ("pinnacle", "h2h", "Draw", None, 3.90, T0),
    ]
    board, _ = board_from_rows(rows, home_team=HOME, away_team=AWAY)
    assert board["pinnacle"]["Draw"]["open"] == 3.60


def test_rows_for_another_market_are_skipped_without_counting_as_failures():
    rows = [
        ("pinnacle", "h2h", "Draw", None, 3.60, T0),
        ("pinnacle", "totals", "Over", 2.5, 1.95, T0),
        ("pinnacle", "soccer.anytime_goalscorer/period=ft", "Haaland", None, 2.1, T0),
    ]
    board, unmapped = board_from_rows(rows, home_team=HOME, away_team=AWAY)
    assert set(board["pinnacle"]) == {"Draw"}
    assert unmapped == 0, (
        "a goalscorer line is not a broken h2h row. Cloudbet ships hundreds of "
        "them per fixture and counting them buried the failures that matter"
    )


def test_an_unresolvable_outcome_in_a_market_we_model_is_a_real_failure():
    rows = [("pinnacle", "h2h", "Some Other Club", None, 3.60, T0)]
    board, unmapped = board_from_rows(rows, home_team=HOME, away_team=AWAY)
    assert board == {}
    assert unmapped == 1


def test_a_totals_line_we_do_not_model_is_not_a_translation_failure():
    # Over/Under 3.5 is a different market from Over/Under 2.5, in exactly the
    # way an Asian handicap is. odds-api.io ships lines from 0.5 to 7.5 in
    # quarter steps, and counting them reported 46 failures on one live board.
    rows = [
        ("betfair_ex_uk", "Totals", "over", 0.5, 1.08, T0),
        ("betfair_ex_uk", "Totals", "under", 3.5, 1.35, T0),
        ("betfair_ex_uk", "Totals", "over", 4.25, 6.40, T0),
    ]
    board, unmapped = board_from_rows(
        rows, home_team=HOME, away_team=AWAY, market="totals"
    )
    assert board == {}
    assert unmapped == 0


def test_an_unresolvable_outcome_at_the_line_we_model_is_still_a_failure():
    # The line matches, so this row IS ours and its outcome genuinely failed to
    # translate. Widening the "not our market" test must not swallow this.
    rows = [("betfair_ex_uk", "Totals", "sideways", 2.5, 1.95, T0)]
    _board, unmapped = board_from_rows(
        rows, home_team=HOME, away_team=AWAY, market="totals"
    )
    assert unmapped == 1


def test_the_live_price_lands_where_the_model_learned_a_coefficient():
    """It goes in the 'open' slot, and 'close' stays absent rather than being
    filled with the same number — a live price is not a closing price."""
    rows = [("pinnacle", "h2h", "Draw", None, 3.60, T0)]
    board, _ = board_from_rows(rows, home_team=HOME, away_team=AWAY)
    assert board["pinnacle"]["Draw"] == {"open": 3.60, "close": None}


def test_a_provider_spelling_translates_through_the_leagues_alias_map():
    """The defect the alias layer created one layer over.

    Merging two providers onto one `event_key` rewrites the EVENT's team names
    to the archive's spelling. It does not rewrite the quote's `outcome_name`,
    which Section 3 stores verbatim on purpose - so The Odds API kept naming
    the 1X2 outcomes "Wolverhampton Wanderers"/"Stoke City" on an event that
    now read "Wolves"/"Stoke", both team outcomes failed to translate, only
    "Draw" survived, and no Odds API book priced the full market. The fixture
    then fell to Cloudbet's single price and was declined below the three-book
    minimum. 79 of 130 live fixtures, the day after the aliases landed.
    """
    alias = {"wolverhampton wanderers": "Wolves", "stoke city": "Stoke"}
    rows = [
        ("bet365_uk", "h2h", "Wolverhampton Wanderers", None, 1.54, T0),
        ("bet365_uk", "h2h", "Draw", None, 4.50, T0),
        ("bet365_uk", "h2h", "Stoke City", None, 6.80, T0),
    ]

    board, unmapped = board_from_rows(rows, home_team="Wolves", away_team="Stoke")
    assert unmapped == 2, "without the map, both team outcomes are lost"
    assert set(board["bet365_uk"]) == {"Draw"}

    board, unmapped = board_from_rows(
        rows,
        home_team="Wolves",
        away_team="Stoke",
        team_alias=lambda name: alias.get(name.lower(), name),
    )
    assert unmapped == 0
    assert set(board["bet365_uk"]) == {"Home", "Draw", "Away"}


def test_an_event_stored_before_the_alias_existed_still_matches():
    """Both sides go through the map, not only the outcome. An event row written
    before its league had aliases carries the provider's spelling, and matching
    a canonical outcome against it would fail in the other direction."""
    alias = {"wolverhampton wanderers": "Wolves"}
    rows = [("bet365_uk", "h2h", "Wolves", None, 1.54, T0)]
    board, unmapped = board_from_rows(
        rows,
        home_team="Wolverhampton Wanderers",
        away_team="Stoke",
        team_alias=lambda name: alias.get(name.lower(), name),
    )
    assert unmapped == 0
    assert board["bet365_uk"]["Home"]["open"] == 1.54
