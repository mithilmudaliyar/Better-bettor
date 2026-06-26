"""Feature store, with the look-ahead guarantee as the headline (Section 8).

Everything downstream — the backtest, the promotion gate, eventually real money
— rests on a feature row containing only what was knowable before kickoff. So
these tests are mostly about what a row must NOT contain.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import features
from better_bettor.features import (
    ASIAN_HANDICAP,
    ELO_START,
    FORM_WINDOW,
    TOTALS,
    build_features,
    upcoming_features,
)

START = datetime(2024, 8, 1, 15, 0, tzinfo=UTC)


def match(day, home, away, home_goals, away_goals):
    kickoff = START + timedelta(days=day)
    return {
        "event_key": f"epl:{kickoff:%Y-%m-%d}:{home}:{away}".lower(),
        "league_key": "epl",
        "kickoff": kickoff,
        "home_team": home,
        "away_team": away,
        "home_goals": home_goals,
        "away_goals": away_goals,
    }


def series(scores, home="A", away="B"):
    """One match a week between the same two teams, with the given scores."""
    return [match(7 * i, home, away, hg, ag) for i, (hg, ag) in enumerate(scores)]


# --------------------------------------------------------------------------
# The guarantee
# --------------------------------------------------------------------------


def test_appending_future_matches_cannot_change_an_earlier_feature_row():
    # The whole point of the module. If later matches shift an earlier row, the
    # backtest is scoring a model that saw the answer.
    early = build_features(series([(1, 0)] * 12))
    late = build_features(series([(1, 0)] * 12 + [(5, 0)] * 6))

    for before, after in zip(early, late[: len(early)], strict=True):
        assert before.event_key == after.event_key
        assert before.features == after.features


def test_a_matchs_own_score_does_not_appear_in_its_own_feature_row():
    # A 6-0 and a 0-6 are the same match from the feature store's point of view,
    # because neither has happened yet when the row is written.
    thrashing = build_features(series([(1, 0)] * 8 + [(6, 0)]))
    reverse = build_features(series([(1, 0)] * 8 + [(0, 6)]))

    assert thrashing[-1].event_key == reverse[-1].event_key
    assert thrashing[-1].features == reverse[-1].features
    # ...and the label, which is the answer, does differ.
    assert thrashing[-1].label != reverse[-1].label


def test_form_reflects_only_matches_already_played():
    rows = build_features(series([(3, 0)] * 8))
    # A has won every prior match, B has lost every prior match, and neither
    # tally includes the match the row describes.
    assert rows[0].features["form_points_home"] == 3.0
    assert rows[0].features["form_points_away"] == 0.0


def test_elo_moves_only_between_rows_never_within_one():
    rows = build_features(series([(3, 0)] * 8))
    elos = [r.features["elo_home"] for r in rows]
    assert elos == sorted(elos), "a winning team's rating should rise across rows"
    assert elos[0] > ELO_START


# --------------------------------------------------------------------------
# Insufficient data is reported, not filled in
# --------------------------------------------------------------------------


def test_no_row_is_emitted_before_a_team_has_enough_history():
    rows = build_features(series([(1, 0)] * 10), min_history=FORM_WINDOW)
    assert len(rows) == 10 - FORM_WINDOW


def test_a_team_with_no_prior_fixture_reports_unknown_rest_days_not_zero():
    # Zero rest days would assert the team played yesterday, which is a claim.
    rows = build_features(series([(1, 0)] * 8), min_history=0)
    assert rows[0].features["rest_days_home"] is None
    assert rows[1].features["rest_days_home"] == 7.0


def test_a_gap_longer_than_an_off_season_is_an_absence_and_not_rest():
    """A promoted club's previous match in THIS division can be years old.

    The previous fixture is looked up within one league, so a returning club
    reports a gap that is not rest at all. Live on 2026-08-29, Paderborn's
    bundesliga row read `rest_days_away = 2254` - 6.2 years - while every other
    club on the board read 105, the summer break.

    Two costs, both measured over 151,456 pooled rows in nine leagues. The 501
    such rows (0.33%) raised the standard deviation from 13.66 to 94.84, and
    `StandardScaler` divides by it, so every ordinary fixture's rest signal was
    compressed to a seventh of its scale. And where they do appear they
    dominate: 2,254 days is 22 sd out, it contributed 47.4% of the gross push
    on that fixture - more than the cross-book consensus - and the resulting
    Under moved 61.7% -> 49.6% once bounded, taking the largest claimed edge on
    the whole live board with it.

    INSUFFICIENT rather than a cap, deliberately: capping would assert they had
    a normal summer off, which is the guess-dressed-as-an-observation the
    no-prior-fixture case above already refuses.
    """
    from better_bettor.features import MAX_REST_DAYS, _rest_days

    kickoff = datetime(2026, 8, 29, tzinfo=UTC)

    # An ordinary week, and a full off-season, are both real observations.
    assert _rest_days(kickoff - timedelta(days=7), kickoff) == 7.0
    assert _rest_days(kickoff - timedelta(days=105), kickoff) == 105.0
    assert _rest_days(
        kickoff - timedelta(days=MAX_REST_DAYS), kickoff
    ) == MAX_REST_DAYS

    # Beyond it, we do not know how rested they are - only that they were not
    # in this division.
    assert _rest_days(kickoff - timedelta(days=MAX_REST_DAYS + 1), kickoff) is None
    assert _rest_days(kickoff - timedelta(days=2254), kickoff) is None


def test_a_team_with_no_history_starts_from_the_baseline_rating():
    rows = build_features(series([(1, 0)] * 8), min_history=0)
    assert rows[0].features["elo_home"] == ELO_START
    assert rows[0].features["form_points_home"] is None


# --------------------------------------------------------------------------
# Market features
# --------------------------------------------------------------------------


def _odds(event_key, opening, closing=None, book="pinnacle", extra_books=None):
    """event -> bookmaker -> outcome -> {open, close}, as the loader returns it."""
    prices = {
        name: {"open": price, "close": None}
        for name, price in zip(("Home", "Draw", "Away"), opening, strict=True)
    }
    if closing:
        for name, price in zip(("Home", "Draw", "Away"), closing, strict=True):
            prices[name]["close"] = price
    books = {book: prices}
    for other, other_opening in (extra_books or {}).items():
        books[other] = {
            name: {"open": price, "close": None}
            for name, price in zip(("Home", "Draw", "Away"), other_opening, strict=True)
        }
    return {event_key: books}


def _row_for(matches, odds):
    target = matches[-1]["event_key"]
    rows = build_features(matches, odds, min_history=0)
    return next(r for r in rows if r.event_key == target)


def test_market_probabilities_have_the_vig_removed():
    matches = series([(1, 0)] * 8)
    # 1.9 / 3.8 / 3.8 is a ~5% overround: the raw implied probabilities sum to
    # more than one, and feeding that in teaches the model the book's margin.
    row = _row_for(matches, _odds(matches[-1]["event_key"], (1.9, 3.8, 3.8)))
    probs = [row.features[f"market_prob_{k}"] for k in ("home", "draw", "away")]

    assert abs(sum(probs) - 1.0) < 1e-9
    assert all(0.0 < p < 1.0 for p in probs)
    assert row.features["market_overround_open"] > 0.05
    assert probs[0] < 1.0 / 1.9, "the de-vigged price must be below the raw implied one"


def test_a_partially_priced_market_is_left_unknown_rather_than_normalized():
    # Normalizing over two of three outcomes invents a probability: the missing
    # leg's share has to go somewhere, and it goes into the other two.
    matches = series([(1, 0)] * 8)
    row = _row_for(matches, _odds(matches[-1]["event_key"], (1.9, None, 3.8)))
    assert row.features["market_prob_home"] is None
    assert row.features["market_overround_open"] is None


def test_closing_price_features_are_named_so_they_cannot_be_used_by_accident():
    matches = series([(1, 0)] * 8)
    row = _row_for(
        matches, _odds(matches[-1]["event_key"], (1.9, 3.8, 3.8), closing=(1.8, 3.9, 4.2))
    )
    # Known only at kickoff, so the name says so: a bet placed at the open could
    # not have seen it, and a backtest has to opt in deliberately.
    assert row.features["closing_prob_home_at_kickoff"] is not None
    assert row.features["drift_home_open_to_close"] is not None
    assert row.features["market_prob_home"] != row.features["closing_prob_home_at_kickoff"]


def test_a_match_with_no_odds_still_produces_a_row():
    rows = build_features(series([(1, 0)] * 8), {}, min_history=0)
    assert rows
    assert rows[0].features["market_prob_home"] is None
    assert rows[0].features["elo_home"] is not None


# --------------------------------------------------------------------------
# Labels
# --------------------------------------------------------------------------


def test_labels_follow_the_score():
    rows = build_features(series([(2, 1), (1, 1), (0, 2)]), min_history=0)
    assert [r.label for r in rows] == ["H", "D", "A"]


# --------------------------------------------------------------------------
# A second market, through the same pipeline (Section 6 model factory)
# --------------------------------------------------------------------------


def test_totals_labels_are_derived_from_the_combined_score():
    rows = build_features(series([(2, 1), (1, 1), (3, 3)]), min_history=0, market=TOTALS)
    # 3 goals is over 2.5; 2 is under; 6 is over. The 2.5 line cannot push, so
    # there is no third state to get wrong.
    assert [r.label for r in rows] == ["O", "U", "O"]


def test_the_totals_market_reads_its_own_prices_not_the_match_odds():
    matches = series([(1, 0)] * 8)
    event = matches[-1]["event_key"]
    prices = {
        event: {
            "pinnacle": {
                "Over": {"open": 1.9, "close": None},
                "Under": {"open": 2.0, "close": None},
                # A 1X2 price sitting in the same payload must not be picked up.
                "Home": {"open": 1.2, "close": None},
            }
        }
    }
    rows = build_features(matches, prices, min_history=0, market=TOTALS)
    row = next(r for r in rows if r.event_key == event)
    assert row.features["market_prob_over"] is not None
    assert row.features["market_prob_under"] is not None
    assert "market_prob_home" not in row.features
    assert abs(row.features["market_prob_over"] + row.features["market_prob_under"] - 1.0) < 1e-9


def test_an_unknown_market_raises_rather_than_defaulting_to_match_odds():
    with pytest.raises(KeyError):
        build_features(series([(1, 0)] * 8), market="corners")


# --------------------------------------------------------------------------
# Cross-book consensus and outlier pricing (Section 8)
# --------------------------------------------------------------------------


def test_consensus_is_the_average_across_books_and_spread_measures_disagreement():
    matches = series([(1, 0)] * 8)
    event = matches[-1]["event_key"]
    odds = _odds(
        event,
        (1.9, 3.8, 3.8),
        extra_books={"bet365": (2.1, 3.6, 3.7), "williamhill": (1.8, 3.9, 4.0)},
    )
    row = _row_for(matches, odds)

    assert row.features["books_priced"] == 3.0
    assert row.features["consensus_spread_home"] > 0
    # Pinnacle rates Home higher than the field here, and the deviation is the
    # outlier signal rather than the price itself.
    assert row.features["benchmark_vs_consensus_home"] == pytest.approx(
        row.features["market_prob_home"] - row.features["consensus_prob_home"]
    )


def test_a_single_book_has_no_spread_which_is_not_the_same_as_agreement():
    matches = series([(1, 0)] * 8)
    row = _row_for(matches, _odds(matches[-1]["event_key"], (1.9, 3.8, 3.8)))
    assert row.features["books_priced"] == 1.0
    assert row.features["consensus_spread_home"] is None


def test_the_publishers_aggregate_columns_are_not_counted_as_books():
    # Max/Avg are computed FROM the real books; counting them would double-weight
    # the consensus being measured.
    matches = series([(1, 0)] * 8)
    odds = _odds(
        matches[-1]["event_key"],
        (1.9, 3.8, 3.8),
        extra_books={"market_avg": (1.9, 3.8, 3.8), "market_max": (2.0, 4.0, 4.1)},
    )
    row = _row_for(matches, odds)
    assert row.features["books_priced"] == 1.0


def test_the_best_available_price_beats_any_single_book_on_margin():
    # A bet is placed at the best price on offer, not the average. Taking the
    # best of several books strips much of the margin on its own.
    matches = series([(1, 0)] * 8)
    odds = _odds(
        matches[-1]["event_key"],
        (1.9, 3.8, 3.8),
        extra_books={"bet365": (2.1, 3.6, 3.7), "williamhill": (1.8, 4.1, 4.0)},
    )
    row = _row_for(matches, odds)
    assert row.features["best_price_overround"] < row.features["market_overround_open"]


# --------------------------------------------------------------------------
# Fixtures that have not been played (Section 11 Phase A)
# --------------------------------------------------------------------------


def _played(n, *, home, away, home_goals=1, away_goals=0, day=1):
    return {
        "event_key": f"m{n}",
        "league_key": "epl",
        "kickoff": datetime(2026, 1, day, 15, 0, tzinfo=UTC),
        "home_team": home,
        "away_team": away,
        "home_goals": home_goals,
        "away_goals": away_goals,
    }


def _season(home="Arsenal", away="Chelsea", count=12):
    return [
        _played(i, home=home, away=away, day=i + 1)
        for i in range(count)
    ]


def test_an_upcoming_fixture_is_featurized_from_the_same_state_as_training():
    """The point of sharing the walk: the live row and the backtest row it will
    become must be produced by one piece of code, or a feature quietly means
    two different things."""
    history = _season()
    trained = build_features(history, min_history=2)
    upcoming = upcoming_features(
        history,
        [
            {
                "event_key": "next",
                "league_key": "epl",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "commence_time": datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
            }
        ],
        min_history=2,
    )
    assert len(upcoming) == 1
    row = upcoming[0]
    assert not row.insufficient_history
    # Arsenal won every match in the fixture history, so its Elo has climbed
    # above the away side's — the state carried forward, not reset.
    assert row.features["elo_home"] > row.features["elo_away"]
    assert set(trained[0].features) <= set(row.features)


def test_a_team_with_no_history_is_flagged_rather_than_predicted_on_silently():
    upcoming = upcoming_features(
        _season(),
        [
            {
                "event_key": "promoted",
                "league_key": "epl",
                "home_team": "Arsenal",
                "away_team": "Newly Promoted FC",
                "commence_time": datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
            }
        ],
        min_history=5,
    )
    assert upcoming[0].insufficient_history is True
    assert upcoming[0].features["form_points_away"] is None


def test_a_live_board_produces_the_same_market_features_training_saw():
    board = {
        "pinnacle": {
            "Home": {"open": 2.0, "close": None},
            "Draw": {"open": 4.0, "close": None},
            "Away": {"open": 4.0, "close": None},
        }
    }
    row = upcoming_features(
        _season(),
        [
            {
                "event_key": "next",
                "league_key": "epl",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "commence_time": datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
            }
        ],
        {"next": board},
        min_history=2,
    )[0]
    assert row.features["market_prob_home"] == pytest.approx(0.5)
    assert row.features["best_price_home"] == 2.0
    # No closing price exists for a match that has not been played, and none is
    # invented from the live one.
    assert row.features["closing_prob_home_at_kickoff"] is None


def test_two_upcoming_fixtures_for_one_team_do_not_advance_its_state():
    """The second fixture is featurized as though the first had not happened,
    because it has not."""
    fixtures = [
        {
            "event_key": "a",
            "league_key": "epl",
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "commence_time": datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
        },
        {
            "event_key": "b",
            "league_key": "epl",
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "commence_time": datetime(2026, 2, 8, 15, 0, tzinfo=UTC),
        },
    ]
    first, second = upcoming_features(_season(), fixtures, min_history=2)
    assert first.features["elo_home"] == second.features["elo_home"]
    assert first.features["matches_played_home"] == second.features["matches_played_home"]


def test_a_fixture_with_no_kickoff_at_all_is_an_error_not_a_guess():
    with pytest.raises(KeyError):
        upcoming_features(
            _season(),
            [{"event_key": "x", "league_key": "epl", "home_team": "A", "away_team": "B"}],
        )


# --------------------------------------------------------------------------
# A variable-line market (Section 6 model factory, item 8's blocker)
# --------------------------------------------------------------------------


def ah(day, home_goals, away_goals, point):
    """One handicap fixture, with the line as a property of the ROW."""
    row = match(day, "A", "B", home_goals, away_goals)
    row["point"] = point
    return row


def test_a_half_line_handicap_settles_from_the_home_perspective():
    # -0.5 gives away half a goal, so it is exactly "did the home team win".
    # +0.5 is "did the home team avoid losing". Both verified against the
    # archive: at -0.5 the cover rate equals the home-win rate to four places.
    rows = build_features(
        [ah(0, 2, 1, -0.5), ah(7, 1, 1, -0.5), ah(14, 1, 1, 0.5), ah(21, 0, 2, 1.5)],
        min_history=0,
        market=ASIAN_HANDICAP,
    )
    assert [r.label for r in rows] == ["H", "A", "H", "A"]


def test_the_line_rides_on_the_row_so_one_market_carries_many_lines():
    # The thing that made this market not fit: two fixtures, same market,
    # different lines, and the same score settling opposite ways.
    rows = build_features(
        [ah(0, 1, 0, -1.5), ah(7, 1, 0, 1.5)], min_history=0, market=ASIAN_HANDICAP
    )
    assert [r.label for r in rows] == ["A", "H"]
    assert [r.point for r in rows] == [-1.5, 1.5]


@pytest.mark.parametrize("point", [-1.0, 0.0, 2.0, -0.25, 0.75, 1.25, -3.75, None])
def test_an_unlabelable_line_is_dropped_rather_than_guessed_a_side(point):
    # Integer lines push and quarter lines split the stake; `settlements.result`
    # holds neither. 52% of the archive's handicap rows are quarter-lines, so a
    # market that silently picked a side here would mislabel most of its own
    # training data. Dropped in `label_for`, not by a caller's WHERE clause.
    rows = build_features([ah(0, 1, 0, point)], min_history=0, market=ASIAN_HANDICAP)
    assert rows == []


def test_a_fixed_line_market_ignores_a_line_offered_on_the_row():
    # Over/Under 2.5 owns its line. A stray `point` on the match must not
    # silently move the market being modelled.
    rows = build_features([ah(0, 2, 1, 5.5)], min_history=0, market=TOTALS)
    assert [r.label for r in rows] == ["O"]
    assert rows[0].point is None


# --------------------------------------------------------------------------
# The archive spells teams one way and the live board another
# --------------------------------------------------------------------------


def _fixture(home, away):
    return {
        "event_key": "next",
        "league_key": "epl",
        "home_team": home,
        "away_team": away,
        "commence_time": datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
    }


def test_a_live_spelling_the_archive_does_not_use_finds_no_history():
    """The defect, stated as the behaviour it produced.

    `state` is keyed by the ARCHIVE's names, because the walk reads
    match_results. A live fixture carries the PROVIDER's name, which Section 3
    stores verbatim. Looking one up with the other returns an empty state -
    silently, because the state map defaults - so a club with two decades of
    history is featurized as a debutant.
    """
    history = _season()

    upcoming = upcoming_features(history, [_fixture("Arsenal FC", "Chelsea FC")], min_history=2)

    assert upcoming[0].insufficient_history
    assert upcoming[0].features["matches_played_home"] == 0


def test_the_alias_layer_is_what_makes_the_lookup_work():
    """Same fixture, same provider spelling, with the registry consulted.

    Live: Real Sociedad, Atletico Madrid, Inter Milan, Eintracht Frankfurt and
    every other club the archive abbreviates were all being predicted with a
    blank history until this was wired. On one real fixture `villarreal` had
    762 matches and `villarrealcf` had none.
    """
    history = _season()
    alias = {"Arsenal FC": "Arsenal", "Chelsea FC": "Chelsea"}

    upcoming = upcoming_features(
        history,
        [_fixture("Arsenal FC", "Chelsea FC")],
        team_alias=lambda name: alias.get(name, name),
        min_history=2,
    )

    assert not upcoming[0].insufficient_history
    assert upcoming[0].features["matches_played_home"] > 0


def test_a_name_the_alias_map_does_not_know_is_passed_through_unchanged():
    """`canonical_team` returns an unknown name as-is, so a club that needs no
    alias must keep working - and a genuinely new club must still read as new
    rather than being mapped onto someone else."""
    history = _season()

    upcoming = upcoming_features(
        history,
        [_fixture("Arsenal", "Chelsea")],
        team_alias=lambda name: name,
        min_history=2,
    )

    assert not upcoming[0].insufficient_history


def test_a_set_of_prices_that_is_not_a_book_does_not_become_probabilities():
    """`remove_vig` normalises whatever it is handed, so garbage comes back
    looking like a confident opinion.

    Measured on one live tick: every traditional bookmaker sat between 1.05 and
    1.135 with none implausible, while `betfair_ex_uk` produced overrounds of
    1.320, 1.475, 1.708, 1.794, 2.105 and 2.655 on six fixtures. An exchange
    quotes best-available, so an unmatched selection sits at the far end of the
    ladder and the three "prices" stop being one market - but they de-vigged
    cleanly into `consensus_prob_*`, at the same weight as a real book, and
    that feature is the model's most important input and the baseline every
    edge is computed against.
    """
    coherent = [2.10, 3.40, 3.80]
    assert sum(1 / p for p in coherent) < features.MAX_PLAUSIBLE_OVERROUND
    assert features._fair_probabilities(coherent) is not None

    # betfair on scottish_prem:2026-08-30:dundee:hibernian, overround 2.105.
    not_a_book = [1.83, 3.05, 1.09]
    assert sum(1 / p for p in not_a_book) > features.MAX_PLAUSIBLE_OVERROUND
    assert features._fair_probabilities(not_a_book) is None


def test_the_bound_clears_every_legitimate_margin_measured():
    """It has to sit above the widest real book and below the garbage.

    Of 463,051 complete h2h books in the archive it excludes SEVEN, and the
    benchmark book's own maximum is 1.113 - so `market_prob_*`, which is the
    yardstick every published number in this project is measured against,
    cannot be affected at all. A bound at 1.15 would have taken 442 archive
    books, some of them real 2000s margins on lower-league fixtures.
    """
    widest_real_book_seen_live = 1.135
    benchmark_archive_maximum = 1.113
    tightest_garbage_seen_live = 1.320

    assert features.MAX_PLAUSIBLE_OVERROUND > widest_real_book_seen_live
    assert features.MAX_PLAUSIBLE_OVERROUND > benchmark_archive_maximum
    assert features.MAX_PLAUSIBLE_OVERROUND < tightest_garbage_seen_live
