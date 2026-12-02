"""Settlement: three states, and the difference between them (Section 12).

The expensive bug here is not a crash. It is a void quietly counted as a loss,
or an unplayed match settled as one — both of which produce a plausible number
that is wrong, and neither of which raises.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.features import ASIAN_HANDICAP, MARKETS, MATCH_ODDS, TOTALS
from better_bettor.paper import Result
from better_bettor.settle import outcome_won, settle_prediction

H2H = MARKETS[MATCH_ODDS]
OU = MARKETS[TOTALS]


def prediction(**over):
    base = dict(
        id=1,
        outcome_name="Home",
        stake=10.0,
        odds_at_prediction=2.0,
        home_goals=2,
        away_goals=1,
        status="finished",
    )
    return {**base, **over}


@pytest.mark.parametrize(
    ("outcome", "home_goals", "away_goals", "expected"),
    [
        ("Home", 2, 1, True),
        ("Home", 1, 1, False),
        ("Draw", 1, 1, True),
        ("Away", 0, 3, True),
        ("Away", 3, 0, False),
    ],
)
def test_match_odds_settle_against_the_score(outcome, home_goals, away_goals, expected):
    assert outcome_won(H2H, outcome, home_goals, away_goals) is expected


def test_totals_settle_against_the_line_the_market_defines():
    assert outcome_won(OU, "Over", 2, 1) is True
    assert outcome_won(OU, "Under", 1, 1) is True
    assert outcome_won(OU, "Over", 1, 1) is False


def test_a_winner_returns_stake_times_price():
    settlement = settle_prediction(prediction(), definition=H2H)
    assert settlement.result is Result.WON
    assert settlement.returned == 20.0


def test_a_loser_returns_nothing():
    settlement = settle_prediction(
        prediction(home_goals=0, away_goals=1), definition=H2H
    )
    assert settlement.result is Result.LOST
    assert settlement.returned == 0.0


@pytest.mark.parametrize("status", ["postponed", "abandoned", "cancelled"])
def test_a_fixture_that_will_not_be_played_voids_and_returns_the_stake(status):
    settlement = settle_prediction(
        prediction(status=status, home_goals=None, away_goals=None), definition=H2H
    )
    assert settlement.result is Result.VOID
    assert settlement.returned == 10.0


def test_a_void_beats_a_score_that_somehow_exists_for_an_abandoned_match():
    """An abandoned match may carry a partial score. It is still void — the
    result did not stand, and settling on it would pay out on a match that
    never finished."""
    settlement = settle_prediction(
        prediction(status="abandoned", home_goals=1, away_goals=0), definition=H2H
    )
    assert settlement.result is Result.VOID


def test_an_unplayed_match_is_not_settleable_and_is_not_a_void():
    assert (
        settle_prediction(
            prediction(home_goals=None, away_goals=None, status="scheduled"),
            definition=H2H,
        )
        is None
    ), "a missing result is 'wait', never a positive statement that it voided"


def test_a_played_match_the_archive_has_not_published_stays_open():
    assert (
        settle_prediction(
            prediction(home_goals=None, away_goals=None, status="finished"),
            definition=H2H,
        )
        is None
    )


def test_a_zero_stake_shadow_prediction_settles_through_the_same_path():
    """Phase A rows are structurally settled bets with a stake of zero, which is
    why the calibration machinery never has to special-case them."""
    settlement = settle_prediction(prediction(stake=0.0), definition=H2H)
    assert settlement.result is Result.WON
    assert settlement.returned == 0.0


# --------------------------------------------------------------------------
# A per-fixture line is not optional (Section 12)
# --------------------------------------------------------------------------

AH = MARKETS[ASIAN_HANDICAP]


def test_a_handicap_will_not_settle_without_the_line_it_was_struck_at():
    # The trap this guard exists for: `label_for` returns None for a line it
    # cannot label, and a missing line used to compare against None, miss, and
    # settle the bet as a LOSS. A wrong payout with nothing raised anywhere.
    with pytest.raises(ValueError, match="per-fixture line"):
        outcome_won(AH, "Home", 2, 1)


@pytest.mark.parametrize("point", [0.0, -1.0, -0.25, 0.75])
def test_a_handicap_that_pushes_or_splits_refuses_to_settle(point):
    with pytest.raises(ValueError, match="two states"):
        outcome_won(AH, "Home", 2, 1, point)


def test_a_half_line_handicap_settles_both_sides_consistently():
    # 2-1 with the home team giving 1.5 goals: the handicap loses.
    assert outcome_won(AH, "Home", 2, 1, -1.5) is False
    assert outcome_won(AH, "Away", 2, 1, -1.5) is True
    assert outcome_won(AH, "Home", 2, 1, -0.5) is True
    assert outcome_won(AH, "Away", 2, 1, -0.5) is False


# --------------------------------------------------------------------------
# `run`, which had no test at all - and the tally that could not tell a slow
# publisher from a fixture nothing will ever settle
# --------------------------------------------------------------------------


def _unplayed(**over):
    row = prediction(**over)
    row["home_goals"] = None
    row["away_goals"] = None
    row["status"] = "scheduled"
    return row


def _tally(rows, *, now, monkeypatch):
    from better_bettor import settle as settle_module

    monkeypatch.setattr(settle_module.db, "current_bankroll", lambda *a, **k: 1000.0)
    monkeypatch.setattr(settle_module.db, "open_predictions", lambda *a, **k: rows)
    monkeypatch.setattr(settle_module.db, "insert_settlement", lambda *a, **k: None)
    monkeypatch.setattr(settle_module.db, "record_bankroll_event", lambda *a, **k: None)

    class _Conn:
        def commit(self):
            pass

    return settle_module.run(_Conn(), "epl", now=now)


def test_a_long_overdue_prediction_is_counted_apart_from_a_merely_pending_one(
    monkeypatch,
):
    """The tally could not tell "the publisher is behind" from "something is
    wrong". Both were `pending`, and the second is what the void state is for.

    Deliberately NOT a void threshold. A void returns the stake and has to be a
    positive statement that the match will not settle, which this module's own
    docstring says must come from the fixture's status - inferring it from an
    absence is the thing being refused. Counting the absence is not.

    It matters because the void path was unreachable until 2026-08-28 (nothing
    wrote `events.status`, so all 312 stored events read `scheduled`), and a
    fixture that vanishes from the board entirely still gets no status update
    even now.
    """
    from better_bettor import settle as settle_module

    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    rows = [
        _unplayed(id=1, commence_time=now - timedelta(days=2)),
        _unplayed(id=2, commence_time=now - timedelta(days=30)),
    ]

    tally = _tally(rows, now=now, monkeypatch=monkeypatch)

    assert tally["pending"] == 2
    assert tally["overdue"] == 1, "only the 30-day-old one"

    text = settle_module.render("epl", "h2h", tally)
    assert "overdue  1" in text
    assert "Not a void" in text


def test_an_unknown_kickoff_is_never_counted_as_overdue(monkeypatch):
    """Absent is not late, and this count exists to be believed."""
    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    tally = _tally(
        [_unplayed(id=1, commence_time=None)], now=now, monkeypatch=monkeypatch
    )
    assert tally["pending"] == 1
    assert tally["overdue"] == 0


def test_a_quiet_tally_does_not_grow_an_overdue_line(monkeypatch):
    """The line appears only when there is something to say."""
    from better_bettor import settle as settle_module

    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    tally = _tally(
        [_unplayed(id=1, commence_time=now - timedelta(hours=6))],
        now=now,
        monkeypatch=monkeypatch,
    )
    assert "overdue" not in settle_module.render("epl", "h2h", tally)


# --------------------------------------------------------------------------
# A result filed under a key the prediction does not carry (2026-12-02).
# Production had 62 League One predictions overdue and growing: every Oxford
# United fixture (the live board says "Oxford United", football-data says
# "Oxford"), plus fixtures that moved date - the key embeds the day, so
# PSG v Lyon predicted for 10-25 never met its 10-26 result.
# --------------------------------------------------------------------------


def _stale(league_home, league_away, commence, **over):
    return _unplayed(
        id=over.pop("id", 1), commence_time=commence,
        home_team=league_home, away_team=league_away, **over,
    )


def _played(home, away, kickoff, home_goals, away_goals):
    return dict(home_team=home, away_team=away, kickoff=kickoff,
                home_goals=home_goals, away_goals=away_goals)


def _run(rows, results, *, league, monkeypatch):
    from better_bettor import settle as settle_module

    written = []
    monkeypatch.setattr(settle_module.db, "current_bankroll", lambda *a, **k: 1000.0)
    monkeypatch.setattr(settle_module.db, "open_predictions", lambda *a, **k: rows)
    monkeypatch.setattr(settle_module.db, "results_since", lambda *a, **k: results)
    monkeypatch.setattr(
        settle_module.db, "insert_settlement", lambda *a, **k: written.append(k)
    )
    monkeypatch.setattr(settle_module.db, "record_bankroll_event", lambda *a, **k: None)

    class _Conn:
        def commit(self):
            pass

    now = datetime(2026, 12, 2, tzinfo=UTC)
    return settle_module.run(_Conn(), league, now=now), written


KICKOFF = datetime(2026, 10, 25, 19, 45, tzinfo=UTC)


def test_a_live_spelling_the_archive_never_uses_still_settles(monkeypatch):
    """Oxford United v Wigan, stored under `oxfordunited`, result under `oxford`."""
    rows = [_stale("Oxford United", "Wigan", KICKOFF, outcome_name="Home")]
    results = [_played("Oxford", "Wigan", KICKOFF, 2, 0)]
    tally, written = _run(rows, results, league="efl_league_one", monkeypatch=monkeypatch)
    assert tally["won"] == 1 and tally["pending"] == 0
    assert written[0]["result"] == "won"


def test_a_fixture_that_slid_a_day_settles_on_its_score(monkeypatch):
    """PSG v Lyon: predicted for 10-25, published under 10-26. Same match."""
    rows = [_stale("Paris SG", "Lyon", KICKOFF, outcome_name="Away")]
    results = [_played("Paris SG", "Lyon", KICKOFF + timedelta(days=1), 2, 0)]
    tally, written = _run(rows, results, league="ligue_1", monkeypatch=monkeypatch)
    assert tally["lost"] == 1
    assert written[0]["result"] == "lost"


def test_a_fixture_replayed_weeks_later_voids_rather_than_settling(monkeypatch):
    """Levante v Ath Bilbao: predicted for 09-16, played 10-21. The match the
    price was taken on did not happen; the result is positive evidence of
    that, so the stake comes back rather than riding a different match."""
    commence = datetime(2026, 9, 16, 19, 30, tzinfo=UTC)
    rows = [_stale("Levante", "Ath Bilbao", commence, stake=10.0)]
    results = [_played("Levante", "Ath Bilbao", commence + timedelta(days=35), 3, 1)]
    tally, written = _run(rows, results, league="la_liga", monkeypatch=monkeypatch)
    assert tally["void"] == 1
    assert written[0]["result"] == "void"
    assert written[0]["returned"] == 10.0


def test_last_seasons_meeting_is_not_evidence_about_this_one(monkeypatch):
    """Doncaster v Leyton Orient was played 2026-01-27. That says nothing about
    the 11-14 fixture, which has no result yet - so it stays open."""
    commence = datetime(2026, 11, 14, 15, 0, tzinfo=UTC)
    rows = [_stale("Doncaster", "Leyton Orient", commence)]
    results = [_played("Doncaster", "Leyton Orient", datetime(2026, 1, 27, tzinfo=UTC), 3, 0)]
    tally, written = _run(rows, results, league="efl_league_one", monkeypatch=monkeypatch)
    assert tally["pending"] == 1 and tally["overdue"] == 1
    assert written == []


def test_the_reverse_fixture_is_a_different_match(monkeypatch):
    rows = [_stale("Paris SG", "Lyon", KICKOFF)]
    results = [_played("Lyon", "Paris SG", KICKOFF + timedelta(days=1), 1, 1)]
    tally, written = _run(rows, results, league="ligue_1", monkeypatch=monkeypatch)
    assert tally["pending"] == 1
    assert written == []
