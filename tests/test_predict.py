"""Phase A/B prediction runner — the parts that decide, not the parts that talk
to a database (Sections 11, 12).

The decision logic is pure on purpose: what gets logged, at what stake, in
which phase, is exactly the code whose bugs are expensive and silent, so it is
testable without a container.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import predict, service
from better_bettor.features import MARKETS, MATCH_ODDS, UpcomingRow
from better_bettor.paper import FLAT_UNTIL_SETTLED, Phase
from better_bettor.predict import Pick, best_offer, picks_for, render

DEFINITION = MARKETS[MATCH_ODDS]
KICKOFF = datetime(2026, 9, 1, 15, 0, tzinfo=UTC)


def make_row(event_key="ek-1"):
    return UpcomingRow(
        event_key=event_key,
        league_key="epl",
        kickoff=KICKOFF,
        home_team="Arsenal",
        away_team="Chelsea",
        features={},
        insufficient_history=False,
    )


BOARD = {
    "pinnacle": {"Home": {"open": 2.10}, "Draw": {"open": 3.40}, "Away": {"open": 3.80}},
    "bet365": {"Home": {"open": 2.05}, "Draw": {"open": 3.60}, "Away": {"open": 4.20}},
}
CONFIDENT = {"Home": 0.60, "Draw": 0.22, "Away": 0.18}


def test_the_best_offer_names_the_book_as_well_as_the_price():
    assert best_offer(BOARD, "Home") == ("pinnacle", 2.10)
    assert best_offer(BOARD, "Away") == ("bet365", 4.20)
    assert best_offer(BOARD, "Over") is None


def test_a_price_at_or_below_evens_is_not_an_offer():
    assert best_offer({"book": {"Home": {"open": 1.0}}}, "Home") is None
    assert best_offer({"book": {"Home": {"open": None}}}, "Home") is None


def test_phase_a_logs_every_outcome_at_zero_stake():
    """Not just the pick. A calibration curve built only from the selections a
    model liked is a curve over the sample where it is most confident."""
    picks = picks_for(
        make_row(), CONFIDENT, BOARD,
        definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
    )
    assert [p.outcome_name for p in picks] == ["Home", "Draw", "Away"]
    assert all(p.stake == 0.0 for p in picks)
    assert all(p.probability > 0 for p in picks)


def test_phase_a_still_records_the_price_each_outcome_could_have_been_taken_at():
    picks = {
        p.outcome_name: (p.bookmaker_key, p.price)
        for p in picks_for(
            make_row(), CONFIDENT, BOARD,
            definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
        )
    }
    assert picks["Away"] == ("bet365", 4.20), (
        "without the book and price, a Phase A prediction cannot be checked "
        "against a closing line for CLV"
    )


def test_phase_b_stakes_only_where_the_model_thinks_the_price_is_wrong():
    picks = {
        p.outcome_name: p
        for p in picks_for(
            make_row(), CONFIDENT, BOARD,
            definition=DEFINITION, phase=Phase.PAPER, bankroll=1000.0, settled_bets=0,
        )
    }
    # 0.60 * 2.10 = 1.26, a positive edge; 0.22 * 3.60 = 0.79, negative.
    assert picks["Home"].stake > 0
    assert picks["Draw"].stake == 0
    assert picks["Away"].stake == 0


def test_a_new_market_bets_flat_rather_than_kelly():
    """Kelly at zero settled bets would stake most aggressively exactly when the
    model has the least evidence it is calibrated (Section 12)."""
    early = picks_for(
        make_row(), CONFIDENT, BOARD,
        definition=DEFINITION, phase=Phase.PAPER, bankroll=1000.0, settled_bets=0,
    )[0]
    seasoned = picks_for(
        make_row(), CONFIDENT, BOARD,
        definition=DEFINITION, phase=Phase.PAPER, bankroll=1000.0,
        settled_bets=FLAT_UNTIL_SETTLED * 20,
    )[0]
    assert early.stake < seasoned.stake


def test_correlated_stakes_on_one_fixture_are_capped_together():
    everything_is_value = {"Home": 0.60, "Draw": 0.40, "Away": 0.40}
    picks = picks_for(
        make_row(), everything_is_value, BOARD,
        definition=DEFINITION, phase=Phase.PAPER, bankroll=1000.0,
        settled_bets=FLAT_UNTIL_SETTLED * 20,
    )
    # The cap is 5% of bankroll. Each stake is rounded to the cent after
    # scaling, so the total can sit a fraction of a cent per selection above
    # it — stated rather than papered over with a loose inequality.
    assert sum(p.stake for p in picks) <= 1000.0 * 0.05 + 0.005 * len(picks)


def test_an_outcome_no_book_prices_is_absent_rather_than_priced_at_zero():
    partial = {"pinnacle": {"Home": {"open": 2.10}, "Draw": {"open": 3.40}}}
    picks = picks_for(
        make_row(), CONFIDENT, partial,
        definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
    )
    assert [p.outcome_name for p in picks] == ["Home", "Draw"]


def test_the_same_board_twice_produces_the_same_idempotency_key():
    first, second = (
        picks_for(
            make_row(), CONFIDENT, BOARD,
            definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
        )[0]
        for _ in range(2)
    )
    assert first.idempotency_key == second.idempotency_key


def test_a_moved_line_is_a_new_observation_not_a_duplicate():
    moved = {"pinnacle": {"Home": {"open": 2.30}}}
    original = picks_for(
        make_row(), CONFIDENT, BOARD,
        definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
    )[0]
    after = picks_for(
        make_row(), CONFIDENT, moved,
        definition=DEFINITION, phase=Phase.OBSERVE, bankroll=1000.0, settled_bets=0,
    )[0]
    assert original.idempotency_key != after.idempotency_key


def test_edge_is_computed_against_the_price_actually_available():
    pick = Pick(make_row(), "Home", 0.60, 2.10, "pinnacle", 0.0)
    assert pick.edge == pytest.approx(0.26)


def test_skipped_fixtures_are_reported_separately_from_having_no_edge():
    output = render([], ["ek-9: no live h2h price within the age bound, skipped"])
    assert "no predictions" in output
    assert "notes" in output
    assert "skipped" in output


def test_a_column_absent_from_the_whole_archive_refuses_to_predict(monkeypatch):
    """Train/serve skew, not a weak feature.

    sklearn's imputer DROPS a column with no observed value, so the live
    board's price for it is discarded and the model predicts off whatever is
    left while looking like it used a price. Same shape as the book-population
    skew Phase 3 found on a live board.
    """
    matches = [
        {
            "event_key": f"epl:{i:04d}",
            "league_key": "epl",
            "kickoff": datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i),
            "home_team": "A" if i % 2 else "B",
            "away_team": "B" if i % 2 else "A",
            "home_goals": i % 3,
            "away_goals": (i + 1) % 3,
        }
        for i in range(60)
    ]
    monkeypatch.setattr(
        "better_bettor.predict.db.load_training_matches", lambda *a, **k: (matches, {})
    )
    picks, notes = predict.run(object(), "epl")
    assert picks == []
    assert any("predicting off a blank" in n for n in notes)
    assert any("consensus_prob_home" in n for n in notes)


def _quote(book, *, minutes_ago, market="h2h", outcome="Home", price=2.0, now=None):
    """One row in the shape `db.latest_quote_rows` returns."""
    now = now or datetime.now(UTC)
    return (book, market, outcome, None, price, now - timedelta(minutes=minutes_ago))


def test_a_book_absent_from_the_newest_refresh_is_not_on_the_board():
    """The guard the 6-hour bound used to be, expressed so it survives widening.

    The outer bound had to widen past one cadence or `predict` could not run
    between ticks at all. Widening it ALONE would have let a book that stopped
    quoting a whole cadence ago sit on the board at a price that was true once
    - the exact thing `db.latest_quote_rows` exists to prevent, arriving
    through the fix for a different question.
    """
    rows = [
        _quote("cloudbet", minutes_ago=1),
        _quote("pinnacle", minutes_ago=3),
        _quote("stopped_quoting", minutes_ago=28 * 60),
    ]

    kept = {row[0] for row in predict._current_refresh(rows)}

    assert kept == {"cloudbet", "pinnacle"}


def test_the_refresh_window_does_not_move_when_the_board_is_a_day_old():
    """Measured against the event's own newest row, never against now.

    Which is what makes it cadence-independent: inside the loop the newest
    quote is seconds old and this is the old 6-hour guard exactly; run by hand
    a day later it is still that guard, which a bound against now cannot be.
    """
    rows = [
        _quote("cloudbet", minutes_ago=25 * 60),
        _quote("pinnacle", minutes_ago=25 * 60 + 5),
        _quote("stopped_quoting", minutes_ago=53 * 60),
    ]

    kept = {row[0] for row in predict._current_refresh(rows)}

    assert kept == {"cloudbet", "pinnacle"}


def test_the_outer_bound_outlives_one_tick_of_the_configured_cadence():
    """Otherwise `predict <league>` is undiagnosable for most of every cycle.

    A flat 6 hours against a 28-hour loop meant every fixture on every league
    reported "no live price within the age bound" between ticks - the same
    sentence a real outage prints. Pinned against the cadence rather than
    restated, so raising the interval without raising this fails here instead
    of on a board a human is trying to read.
    """
    cadence_hours = service.CONFIGURED_INTERVAL_SECONDS / 3600

    assert predict.DEFAULT_MAX_QUOTE_AGE_MINUTES / 60 > cadence_hours
    # ...and under two, or a book absent for a whole tick would still be "on
    # the board" as far as the outer bound is concerned.
    assert predict.DEFAULT_MAX_QUOTE_AGE_MINUTES / 60 < 2 * cadence_hours


def test_a_skip_says_how_old_the_board_is_rather_than_only_that_it_is_old():
    """One sentence was covering the cadence and a genuine outage alike."""
    stored = [_quote("cloudbet", minutes_ago=25 * 60 + 36)]

    assert "25.6h old" in predict._age_note(stored, 2520)


def test_an_age_that_cannot_be_measured_is_not_reported_as_zero():
    """Nothing came back past the outer bound, so there is no age to state."""
    note = predict._age_note([], 2520)

    assert "42.0h" in note
    assert "0.0h old" not in note


def test_a_board_older_than_the_cadence_is_read_but_never_logged():
    """Reading a stale board is diagnosis; writing one is a false ledger row.

    A prediction row asserts an outcome was available at this price at
    `predicted_at`. Against the previous tick's board that is not true - and
    it is a real price that WAS on offer, which is the most convincing kind of
    wrong. Reachable on the ordinary failure path: `cycle` runs `predict` even
    when `ingest` failed, so the board is then a full cadence old.
    """
    cadence_hours = service.CONFIGURED_INTERVAL_SECONDS / 3600
    picks = [
        Pick(make_row("fresh"), "Home", 0.5, 2.0, "cloudbet", stake=0.0),
        Pick(make_row("last-tick"), "Home", 0.5, 2.0, "cloudbet", stake=0.0),
    ]

    kept, held = predict._fresh_enough_to_log(
        picks, {"fresh": 1.0, "last-tick": cadence_hours + 0.1}
    )

    assert [p.row.event_key for p in kept] == ["fresh"]
    assert held == 1


def test_a_board_age_that_was_never_measured_holds_the_pick():
    """An absent measurement is not a fresh one - the rule everywhere here."""
    kept, held = predict._fresh_enough_to_log(
        [Pick(make_row("unmeasured"), "Home", 0.5, 2.0, "cloudbet", stake=0.0)], {}
    )

    assert kept == []
    assert held == 1


def test_a_market_probability_that_was_never_recorded_stays_absent():
    """Phase 9 added a whole column for this number and its rule is Section 2.

    A fixture too thinly priced for a consensus has NO market probability,
    which is not the same as one of 0.5 - and the schema is nullable precisely
    so the two stay apart. `assess` says "none was recorded" rather than "the
    market did not price this outcome", because only one of the two ways NULL
    arrives justifies the second.
    """
    row = make_row()
    priced = Pick(row, "Home", 0.5, 2.0, "cloudbet", stake=0.0)

    assert priced.market_probability is None

    row.features["consensus_prob_home"] = 0.48

    assert Pick(row, "Home", 0.5, 2.0, "cloudbet", stake=0.0).market_probability == 0.48


def test_an_explanation_that_cannot_be_given_does_not_stop_the_prediction():
    """Section 16 refuses a non-linear pipeline rather than approximating it.

    A quietly approximate explanation is worse than none - it reads
    identically. But an absent explanation must not stop a prediction being
    logged, so the refusal becomes one note and the loop carries on.
    """

    class NotLinear:
        pass

    notes = predict._explanations(
        NotLinear(), make_row(), ["elo_diff"], DEFINITION, [0.4, 0.3, 0.3]
    )

    assert len(notes) == 1
    assert "no explanation available" in notes[0]


# --------------------------------------------------------------------------
# The three-book floor, at the level that actually runs it
# --------------------------------------------------------------------------


def _priced_archive(n=80):
    """`load_training_matches`'s two return values, with a real consensus.

    Three books per match, so `consensus_prob_*` has an observed value and
    `run` gets past its blind-column refusal to the code this is about.
    """
    matches, odds = [], {}
    for i in range(n):
        key = f"epl:{i:04d}"
        matches.append(
            {
                "event_key": key,
                "league_key": "epl",
                "kickoff": datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i),
                "home_team": "A" if i % 2 else "B",
                "away_team": "B" if i % 2 else "A",
                # All three labels present. i%3 / (i+1)%3 never draws, and
                # the fitted model then has two classes where the definition
                # has three - which surfaces as a zip length error rather
                # than as anything a reader would recognise.
                "home_goals": (1, 1, 0)[i % 3],
                "away_goals": (0, 1, 1)[i % 3],
            }
        )
        odds[key] = {
            book: {
                name: {"open": price, "close": None}
                for name, price in zip(("Home", "Draw", "Away"), prices, strict=True)
            }
            for book, prices in (
                ("pinnacle", (2.10, 3.40, 3.60)),
                ("bet365", (2.05, 3.50, 3.70)),
                ("williamhill", (2.15, 3.45, 3.55)),
            )
        }
    return matches, odds


def _board_of(books, now=None):
    """`latest_quote_rows` output: every book pricing all three outcomes."""
    now = now or datetime.now(UTC)
    return [
        (book, "h2h", outcome, None, price, now)
        for book in books
        for outcome, price in (("Home", 2.10), ("Draw", 3.40), ("Away", 3.60))
    ]


def _run_with(monkeypatch, books):
    fixture = {
        "event_key": "epl:2026-09-05:arsenal:chelsea",
        "league_key": "epl",
        "home_team": "A",
        "away_team": "B",
        "commence_time": datetime.now(UTC) + timedelta(hours=24),
    }
    monkeypatch.setattr(
        "better_bettor.predict.db.load_training_matches",
        lambda *a, **k: _priced_archive(),
    )
    monkeypatch.setattr(
        "better_bettor.predict.db.load_upcoming_fixtures", lambda *a, **k: [fixture]
    )
    monkeypatch.setattr(
        "better_bettor.predict.db.latest_quote_rows",
        lambda *a, **k: _board_of(books),
    )
    monkeypatch.setattr(
        "better_bettor.predict.db.current_champion", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "better_bettor.predict.db.current_phase", lambda *a, **k: ("A", None)
    )
    monkeypatch.setattr(
        "better_bettor.predict.db.current_bankroll", lambda *a, **k: 1000.0
    )
    monkeypatch.setattr("better_bettor.predict._settled_count", lambda *a, **k: 0)
    return predict.run(object(), "epl", dry_run=True)


def test_a_fixture_below_the_book_floor_is_refused_by_run_itself(monkeypatch):
    """Section 2: insufficient data is reported, never proxied.

    Two books is not a weaker consensus - it is a prediction with its main
    input missing, and the imputer would fill the training median and return a
    confident number off a blank. The guard is exercised for real on the live
    board: one tick on 2026-08-28 logged FIVE of these on bundesliga totals,
    which averages 2.3 the-odds-api books against h2h's 18.
    """
    picks, notes = _run_with(monkeypatch, ["pinnacle", "bet365"])

    assert picks == []
    assert any("below the 3 needed for a consensus" in n for n in notes), notes


def test_the_book_floor_does_not_refuse_what_it_is_guarding(monkeypatch):
    """A guard that refuses everything is indistinguishable from a broken
    pipeline, and this one sits in front of every Phase A row written."""
    picks, notes = _run_with(monkeypatch, ["pinnacle", "bet365", "williamhill"])

    assert picks, notes
    assert not any("below the 3 needed" in n for n in notes), notes


def test_a_selection_already_staked_is_logged_again_but_not_bet_again(monkeypatch):
    """Production, 2026-12-02: efl_champ h2h carried 276 stakes on 159
    selections - Blackburn v Wrexham Away was bet three times as its price
    drifted 2.75 -> 2.78 -> 2.63. A moved price is a new OBSERVATION worth
    keeping (the idempotency key includes it on purpose), but it is the same
    bet, and staking it every tick multiplies exposure by the tick count."""
    from types import SimpleNamespace

    from better_bettor import predict as predict_module
    from better_bettor.paper import Phase
    from better_bettor.predict import Pick, _log

    inserted, staked_events = [], []
    monkeypatch.setattr(predict_module.db, "current_bankroll", lambda *a, **k: 1000.0)
    monkeypatch.setattr(
        predict_module.db, "staked_selections",
        lambda *a, **k: {("champ:blackburn:wrexham", "Away")},
    )
    monkeypatch.setattr(
        predict_module.db, "insert_prediction",
        lambda conn, **k: inserted.append(k) or len(inserted),
    )
    monkeypatch.setattr(
        predict_module.db, "record_bankroll_event",
        lambda conn, **k: staked_events.append(k),
    )
    row = SimpleNamespace(event_key="champ:blackburn:wrexham", league_key="efl_champ",
                          insufficient_history=False, features={})
    picks = [Pick(row, "Away", 0.42, 2.63, "bk", stake=3.21),
             Pick(row, "Home", 0.40, 2.90, "bk", stake=2.00)]

    class _Conn:
        def commit(self):
            pass

    assert _log(_Conn(), picks, version="v1", phase=Phase.PAPER, market_key="h2h") == 2
    by_outcome = {k["outcome_name"]: k["stake"] for k in inserted}
    assert by_outcome == {"Away": 0.0, "Home": 2.00}, "logged, but staked once"
    assert [e["delta"] for e in staked_events] == [-2.00]
