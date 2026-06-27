"""Confidence tiers a pick has to earn (Section 15).

Section 15 names two specific failures, and most of these tests are one or the
other: a confident-sounding probability buying a tier it did not earn, and
"could not evaluate" being reported as "evaluated and declined".
"""

import math
from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.buckets import MIN_BUCKET_SAMPLE, BucketStats
from better_bettor.confidence import (
    Assessment,
    RankedPick,
    Tier,
    assess,
    best_bets,
    bucket_for_price,
    picks_from_open,
    render,
)


def bucket(name="pick'em", *, bets=500, gap=0.0, low=1.90, high=2.30):
    """A band whose actual win rate sits `gap` from its claimed one."""
    predicted = 0.50
    wins = round(bets * (predicted + gap))
    return BucketStats(
        name=name,
        low=low,
        high=high,
        bets=bets,
        wins=wins,
        staked=float(bets),
        returned=float(wins) * 2.0,
        predicted_mean=predicted,
    )


def picked(label, tier, edge, price=2.0):
    return RankedPick(label, Assessment(tier, edge, "because"), price)


# --------------------------------------------------------------------------
# A high number is not an edge
# --------------------------------------------------------------------------


def test_a_confident_probability_against_a_confident_market_is_no_bet():
    # Section 15's own example: 70% against a market implying 68%.
    a = assess(probability=0.70, price=1.43, market_probability=0.68, bucket=bucket(), insufficient_history=False)
    assert a.tier is Tier.NO_BET
    assert not a.bettable


def test_a_modest_probability_with_a_real_edge_beats_a_big_one_without():
    thin_but_high = assess(
        probability=0.80, price=1.25, market_probability=0.79, bucket=bucket(),
        insufficient_history=False,
    )
    modest_but_wide = assess(
        probability=0.30, price=3.30, market_probability=0.24, bucket=bucket(),
        insufficient_history=False,
    )
    assert thin_but_high.tier is Tier.NO_BET
    assert modest_but_wide.bettable


@pytest.mark.parametrize(
    ("edge", "expected"),
    [
        (0.01, Tier.NO_BET),
        (0.025, Tier.THIN),
        (0.04, Tier.MODERATE),
        (0.06, Tier.HIGH),
    ],
)
def test_the_tier_tracks_the_edge_when_the_band_is_calibrated(edge, expected):
    a = assess(
        probability=0.50 + edge,
        price=2.0,
        market_probability=0.50,
        bucket=bucket(gap=0.0),
        insufficient_history=False,
    )
    assert a.tier is expected


# --------------------------------------------------------------------------
# A tier has to have earned its name
# --------------------------------------------------------------------------


def test_a_strong_edge_in_a_miscalibrated_band_is_capped_below_high():
    # The number is big enough; the band has not hit its stated win rate. The
    # system must not be able to call this a sure shot.
    a = assess(
        probability=0.60, price=2.0, market_probability=0.50, bucket=bucket(gap=-0.07),
        insufficient_history=False,
    )
    assert a.tier is Tier.MODERATE
    assert "capped below high confidence" in a.reason


def test_a_strong_edge_in_a_calibrated_band_earns_high():
    a = assess(
        probability=0.60, price=2.0, market_probability=0.50, bucket=bucket(gap=0.0),
        insufficient_history=False,
    )
    assert a.tier is Tier.HIGH
    assert "hit its stated win rate" in a.reason


def test_the_live_archive_earns_nothing_high_because_every_band_is_off():
    """Section 14's real table: every bucket is 3-7 points too optimistic.

    With that record, no edge however large can reach the top tier. That is the
    mechanism working rather than a gap in it.
    """
    for gap in (-0.0570, -0.0395, -0.0304, -0.0720, -0.0683):
        a = assess(
            probability=0.75,
            price=2.0,
            market_probability=0.50,
            bucket=bucket(gap=gap),
        insufficient_history=False,
    )
        assert a.tier is not Tier.HIGH


# --------------------------------------------------------------------------
# Insufficient-data is not no-bet
# --------------------------------------------------------------------------


def test_an_unpriced_market_is_insufficient_data_not_no_bet():
    # No-bet claims an evaluation. There was none: nothing to have an edge over.
    a = assess(probability=0.60, price=2.0, market_probability=None, bucket=bucket(), insufficient_history=False)
    assert a.tier is Tier.INSUFFICIENT_DATA
    assert a.edge is None
    assert not a.bettable


def test_a_band_with_no_track_record_is_insufficient_data_not_no_bet():
    # The edge may be perfectly real. What is missing is any record of whether
    # this price band behaves as the model claims.
    a = assess(
        probability=0.60,
        price=2.0,
        market_probability=0.50,
        bucket=bucket(bets=MIN_BUCKET_SAMPLE - 1),
        insufficient_history=False,
    )
    assert a.tier is Tier.INSUFFICIENT_DATA
    assert a.edge == pytest.approx(0.10)
    assert "no track record" in a.reason


def test_a_missing_bucket_is_insufficient_data_rather_than_assumed_good():
    a = assess(probability=0.60, price=2.0, market_probability=0.50, bucket=None, insufficient_history=False)
    assert a.tier is Tier.INSUFFICIENT_DATA


def test_no_bet_still_reports_the_edge_it_measured():
    # It WAS evaluated, so the number that decided it belongs in the record.
    a = assess(probability=0.51, price=2.0, market_probability=0.50, bucket=bucket(), insufficient_history=False)
    assert a.tier is Tier.NO_BET
    assert a.edge == pytest.approx(0.01)


# --------------------------------------------------------------------------
# Matching a price to its band
# --------------------------------------------------------------------------


def test_a_price_finds_its_own_band():
    stats = [bucket("pick'em"), bucket("longshot", low=4.0, high=math.inf)]
    assert bucket_for_price(2.0, stats).name == "pick'em"
    assert bucket_for_price(9.0, stats).name == "longshot"


def test_a_price_outside_every_band_finds_nothing():
    assert bucket_for_price(0.5, [bucket()]) is None


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def test_the_top_list_ranks_by_tier_before_edge_size():
    # A big edge with no track record must not outrank a smaller earned one.
    top = best_bets(
        [picked("unearned", Tier.MODERATE, 0.20), picked("earned", Tier.HIGH, 0.06)]
    )
    assert [p.label for p in top] == ["earned", "unearned"]


def test_within_a_tier_the_bigger_edge_comes_first():
    top = best_bets(
        [picked("small", Tier.MODERATE, 0.03), picked("big", Tier.MODERATE, 0.04)]
    )
    assert [p.label for p in top] == ["big", "small"]


def test_unbettable_tiers_never_appear_in_the_top_list():
    # The claim of a "best bets" list is that these were evaluated and found
    # worth backing. Neither no-bet nor insufficient-data qualifies.
    top = best_bets(
        [
            picked("nope", Tier.NO_BET, 0.01),
            picked("unknown", Tier.INSUFFICIENT_DATA, 0.20),
        ]
    )
    assert top == []


def test_the_top_n_is_configurable():
    picks = [picked(f"p{i}", Tier.MODERATE, 0.04) for i in range(10)]
    assert len(best_bets(picks)) == 3
    assert len(best_bets(picks, top_n=5)) == 5


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def test_both_display_modes_are_shown():
    text = render([picked("Fulham v Chelsea Away", Tier.MODERATE, 0.04)])
    assert "All candidates" in text
    assert "Best bets right now" in text


def test_an_empty_top_list_explains_itself_rather_than_showing_nothing():
    text = render([picked("nope", Tier.NO_BET, 0.005)])
    assert "Every candidate is either no-bet or insufficient-data" in text


def test_every_candidate_carries_its_reason():
    text = render([picked("x", Tier.THIN, 0.021)])
    assert "because" in text
    assert str(Tier.THIN) in text


def test_a_pick_with_no_measurable_edge_renders_without_inventing_one():
    text = render(
        [RankedPick("x", Assessment(Tier.INSUFFICIENT_DATA, None, "unpriced"), 2.0)]
    )
    assert "n/a" in text
    assert "+0.0%" not in text


def test_nothing_at_all_says_so():
    assert render([]) == "No candidate picks."


# --------------------------------------------------------------------------
# Section 18's live recommendations, built from the open ledger
# --------------------------------------------------------------------------


# Production rows carry the fixture's kickoff, and a candidate must not have
# started. Default it to the future so every existing case still describes a
# bettable pick, and pass `kickoff=` to build the ones that are not.
KICKOFF = datetime(2099, 1, 1, tzinfo=UTC)
PREDICTED_BASE = datetime(2026, 1, 1, tzinfo=UTC)


def open_row(
    outcome,
    *,
    at,
    price=2.0,
    model=0.55,
    market=0.50,
    market_key="h2h",
    kickoff=KICKOFF,
):
    return {
        "event_key": "epl:2026-08-24:fulham:chelsea",
        "market_key": market_key,
        "outcome_name": outcome,
        # A real ledger row carries a timestamp, and the panel now measures
        # against it. `at` stays a tick index: higher is newer.
        "predicted_at": PREDICTED_BASE + timedelta(hours=at),
        "predicted_probability": model,
        "odds_at_prediction": price,
        "market_probability": market,
        "commence_time": kickoff,
    }


def test_a_fixture_that_has_kicked_off_is_not_a_live_candidate():
    """`open_predictions` answers "unsettled", not "bettable".

    A match played two days ago whose result the archive has not published is
    unsettled, and the dashboard was ranking it as a live recommendation at a
    price nobody can take. Two questions, one query, different answers.
    """
    played = datetime(2020, 1, 1, tzinfo=UTC)

    picks = picks_from_open([open_row("Home", at=1, kickoff=played)], [])

    assert picks == []


def test_an_unknown_kickoff_is_not_treated_as_a_future_one():
    """Absent is not "still to come" (Section 4).

    Recommending a bet is the one place a guess costs money, so a row with no
    kickoff is dropped rather than assumed live.
    """
    picks = picks_from_open([open_row("Home", at=1, kickoff=None)], [])

    assert picks == []


def test_a_future_fixture_is_still_a_candidate():
    picks = picks_from_open([open_row("Home", at=1)], [])

    assert len(picks) == 1


def test_one_outcome_seen_on_many_ticks_is_one_candidate_at_the_newest_price():
    """The loop re-predicts an open fixture every tick, so the ledger holds a
    snapshot per tick. Ranking all of them lets one fixture fill a "best bets
    right now" list with copies of itself at prices no longer on offer."""
    rows = [
        open_row("Home", at=1, price=2.00),
        open_row("Home", at=2, price=2.10),
        open_row("Home", at=3, price=2.20),
    ]

    picks = picks_from_open(rows, [])

    assert len(picks) == 1
    assert picks[0].price == 2.20


def test_an_edge_a_hair_under_the_floor_does_not_state_its_own_contradiction():
    """Both sides of the comparison render to one decimal.

    An edge of 0.0199 against a floor of 0.02 printed as "edge +2.0pp is below
    the +2.0pp floor" on the live board (2026-08-27) - a comparison that is
    arithmetically true and reads as false. The relation has to hold for the
    numbers as DISPLAYED, not only for the floats behind them.
    """
    a = assess(
        probability=0.5199, price=2.0, market_probability=0.50, bucket=bucket(),
        insufficient_history=False,
    )

    assert a.tier is Tier.NO_BET
    assert "+2.0pp does not clear the +2.0pp floor" in a.reason
    assert "is below" not in a.reason


def test_a_number_that_is_not_the_number_shown_last_time_says_so():
    """Section 16 requires a changed figure to be explained, not just displayed.

    `explain.describe_shift` was written and tested for exactly this and had no
    caller, and the per-tick dedupe here threw away the only evidence a move
    had happened - it keeps the newest row per outcome and discarded the rest.
    On the live board this surfaces 173 moves across nine leagues, including
    an outcome that went 48.3% -> 61.6% between two ticks with nothing saying
    it had moved.
    """
    rows = [
        open_row("Under", at=1, model=0.483, market_key="totals"),
        open_row("Under", at=2, model=0.616, market_key="totals"),
    ]

    picks = picks_from_open(rows, [])

    assert len(picks) == 1
    assert "moved up from 48.3% to 61.6%" in picks[0].shift
    assert "moved up from 48.3% to 61.6%" in render(picks)


def test_a_pick_seen_once_or_barely_moved_carries_no_shift_line():
    """One observation is not a move, and a rounding-sized wobble is not news.
    Both would put a sentence under every pick that says nothing."""
    once = picks_from_open([open_row("Home", at=1, model=0.50)], [])
    assert once[0].shift is None

    steady = picks_from_open(
        [open_row("Home", at=1, model=0.500), open_row("Home", at=2, model=0.502)], []
    )
    assert steady[0].shift is None


def test_a_candidate_carries_how_old_the_price_it_quotes_is():
    """Keeping the newest of several stale rows does not make any of them fresh.

    `picks_from_open` argues three separate times that a candidate must not be
    shown at a price nobody can take, and then never asks how old the survivor
    is. On the live board (2026-08-27) the candidates spanned 7.8 h to 20.3 h,
    from two different ticks, and every row rendered identically under a panel
    titled "right now".
    """
    now = PREDICTED_BASE + timedelta(hours=21)

    picks = picks_from_open([open_row("Home", at=1)], [], now=now)

    assert picks[0].seen_hours_ago == pytest.approx(20.0)
    assert "seen 20.0h ago" in render(picks)


def test_a_price_that_did_not_move_is_not_a_price_nobody_confirmed():
    """The age is the market's, not the outcome's, and the difference is real.

    `Pick.idempotency_key` includes the price, so an unchanged price writes no
    new row and its `predicted_at` ages with every tick that CONFIRMS it. Read
    per outcome, the number measured how long since the price last moved -
    anti-correlated with the freshness the panel claims. Here Home has stood
    since tick 1 while Away moved at tick 12: the board carried this market 12
    hours in, so Home is 9 h old, not 20 h.
    """
    now = PREDICTED_BASE + timedelta(hours=21)

    picks = picks_from_open(
        [
            open_row("Home", at=1),
            open_row("Away", at=1, model=0.30),
            open_row("Away", at=12, model=0.31),
        ],
        [],
        now=now,
    )
    home = next(p for p in picks if p.label.endswith("Home (h2h)"))

    assert home.seen_hours_ago == pytest.approx(9.0)
    assert "seen 20.0h ago" not in render(picks)


def test_a_second_market_on_one_fixture_keeps_its_own_board_age():
    """h2h and totals are read off the board together but logged apart.

    Sharing one age across the fixture would let a market that moved vouch for
    one that did not - the same over-claim the per-outcome stamp made, a level
    up.
    """
    now = PREDICTED_BASE + timedelta(hours=21)

    picks = picks_from_open(
        [
            open_row("Home", at=1),
            open_row("Over", at=15, market_key="totals"),
        ],
        [],
        now=now,
    )
    ages = {p.label: p.seen_hours_ago for p in picks}

    assert ages["epl:2026-08-24:fulham:chelsea Home (h2h)"] == pytest.approx(20.0)
    assert ages["epl:2026-08-24:fulham:chelsea Over (totals)"] == pytest.approx(6.0)


def test_an_unmeasured_age_reads_as_unknown_rather_than_as_fresh():
    """A pick built without an age is not a pick that was just observed."""
    line = render([picked("x", Tier.MODERATE, 0.05)])

    assert "seen ?" in line
    assert "seen 0.0h ago" not in line


def test_a_pick_with_no_recorded_market_probability_is_insufficient_data():
    """Rows written before the ledger stored what the market thought. Not
    no-bet: no-bet claims an evaluation, and none happened."""
    picks = picks_from_open([open_row("Home", at=1, market=None)], [])

    assert picks[0].assessment.tier is Tier.INSUFFICIENT_DATA
    assert picks[0].assessment.edge is None
    assert "recorded" in picks[0].assessment.reason


def test_the_edge_comes_from_the_stored_market_probability_not_from_the_price():
    """`odds_at_prediction` is the BEST price across books, so 1/price is not
    the market's view - de-vigging a set of best prices de-vigs a book with no
    overround and inflates every edge. The stored consensus is the comparison."""
    picks = picks_from_open([open_row("Home", at=1, price=2.00, model=0.55, market=0.50)], [])

    # 0.55 - 0.50, not 0.55 - (1 / 2.00).
    assert picks[0].assessment.edge == pytest.approx(0.05)


def test_outcomes_of_the_same_fixture_are_separate_candidates():
    rows = [open_row("Home", at=1), open_row("Away", at=1)]

    assert len(picks_from_open(rows, [])) == 2


def test_the_same_outcome_in_different_markets_is_not_deduplicated():
    """Over in totals and Home in h2h share a fixture and nothing else."""
    rows = [
        open_row("Home", at=1, market_key="h2h"),
        open_row("Over", at=1, market_key="totals"),
    ]

    assert len(picks_from_open(rows, [])) == 2


def test_one_fixture_under_two_keys_is_one_candidate_at_the_newest_price():
    """The per-tick dedupe, defeated by a second identity instead of a second tick.

    An alias applied after a prediction was logged gives the fixture a new
    `event_key` and leaves the old rows open under the old one. Ranking on the
    stored key then offered `lille:parissaintgermain Away` and `lille:parissg
    Away` as two candidates, `barcelona:athleticbilbao` and
    `barcelona:athbilbao` as two more, and Racing Santander v Elche as three -
    every duplicate but the newest at a price nobody can take.
    """
    stale = dict(open_row("Away", at=1, price=1.78))
    stale["event_key"] = "ligue_1:2026-08-28:lille:parissaintgermain"
    live = dict(open_row("Away", at=2, price=1.76))
    live["event_key"] = "ligue_1:2026-08-28:lille:parissg"

    canonical = {
        "ligue_1:2026-08-28:lille:parissaintgermain": "ligue_1:2026-08-28:lille:parissg",
    }

    assert len(picks_from_open([stale, live], [])) == 2, "stored keys alone see two"

    picks = picks_from_open(
        [stale, live],
        [],
        resolve_event_key=lambda row: canonical.get(row["event_key"], row["event_key"]),
    )
    assert len(picks) == 1
    assert picks[0].price == 1.76, "the newest observation wins, not the best edge"
    assert "parissg" in picks[0].label


def test_two_real_fixtures_are_not_merged_by_the_resolver():
    """The guard on the guard: resolving to a shared key must come from the alias
    map, never from a coincidence like a shared kickoff in one league."""
    a = dict(open_row("Home", at=1))
    a["event_key"] = "epl:2026-08-29:arsenal:chelsea"
    b = dict(open_row("Home", at=2))
    b["event_key"] = "epl:2026-08-29:everton:fulham"

    picks = picks_from_open([a, b], [], resolve_event_key=lambda row: row["event_key"])
    assert len(picks) == 2


def test_the_edge_is_reported_in_probability_points_not_as_a_return():
    """`predict` and `confidence` both say "edge" and mean different things.

    `confidence` compares the model to the de-vigged market, so its edge is a
    difference between two probabilities. `predict.Pick.edge` is
    `p x price - 1`, the expected return per unit staked. On one live Mainz
    fixture the same pick read **+18.8%** in the dashboard panel and **+43.1%**
    in `predict` - and the panel is the one a human reads before sizing a bet.

    The constants have always said "in probability points" and every render
    site formatted with `%`. The unit is the whole guard, so it gets a test.
    """
    assessment = assess(
        probability=0.617,
        price=2.32,
        market_probability=0.429,
        bucket=None,
        insufficient_history=False,
    )

    assert "+18.8pp" in assessment.reason, assessment.reason
    assert "18.8%" not in assessment.reason

    # And the floor is quoted in the same unit it is compared in.
    no_bet = assess(
        probability=0.50,
        price=2.00,
        market_probability=0.495,
        bucket=None,
        insufficient_history=False,
    )
    assert no_bet.tier is Tier.NO_BET
    assert "+2.0pp floor" in no_bet.reason, no_bet.reason


def test_the_tier_and_the_bucket_table_share_one_calibration_threshold():
    """Two constants for one concept, agreeing by comment.

    `confidence` carried its own 0.02 under "Matches the Section 14 table's own
    threshold" - an agreement nothing enforced. Move either and a band reads
    "calibrated" in the bucket table while being denied the HIGH tier on the
    same screen, which is the disagreement `dashboard._standing` already was.
    """
    from better_bettor import buckets, confidence

    assert confidence.CALIBRATED_TOLERANCE is buckets.CALIBRATION_TOLERANCE


# --------------------------------------------------------------------------
# Out of distribution is not the same cap as no track record
# --------------------------------------------------------------------------


def test_a_fixture_with_no_form_history_cannot_earn_a_tier_however_big_the_edge():
    """The live board's largest edge, 2026-08-28, was a promoted club.

    Elversberg carry zero archive rows, so every non-price feature the model
    received was imputed - and the pick ranked FIRST of ~300 candidates at
    +17.3pp. A band with a perfect track record must not lift that to
    bettable: the band is a claim about the price, and what is missing is the
    fixture's own inputs.
    """
    a = assess(
        probability=0.77,
        price=1.63,
        market_probability=0.597,
        bucket=bucket(gap=0.0),
        insufficient_history=True,
    )
    assert a.tier is Tier.INSUFFICIENT_DATA
    assert not a.bettable
    assert "outside the distribution" in a.reason
    # The edge it claimed is still reported - capped is not unmeasured.
    assert a.edge == pytest.approx(0.173, abs=5e-4)


def test_the_two_caps_do_not_borrow_each_others_reasons():
    # Merging them would send a reader to look at the price band for a problem
    # that is in the fixture, and the other way round.
    history = assess(
        probability=0.60,
        price=2.0,
        market_probability=0.50,
        bucket=bucket(gap=0.0),
        insufficient_history=True,
    )
    band = assess(
        probability=0.60,
        price=2.0,
        market_probability=0.50,
        bucket=bucket(bets=MIN_BUCKET_SAMPLE - 1),
        insufficient_history=False,
    )
    assert history.tier is band.tier is Tier.INSUFFICIENT_DATA
    assert "no track record" not in history.reason
    assert "outside the distribution" not in band.reason


def test_an_unrecorded_history_caps_too_and_says_which_it_is():
    """NULL is "not recorded", never "had history" - the Breaker.tripped rule.

    Rows predating the column read this way, and an unknown must not be able
    to earn a tier an out-of-distribution fixture cannot.
    """
    a = assess(
        probability=0.60,
        price=2.0,
        market_probability=0.50,
        bucket=bucket(gap=0.0),
        insufficient_history=None,
    )
    assert a.tier is Tier.INSUFFICIENT_DATA
    assert "was not recorded" in a.reason
    assert "outside the distribution" not in a.reason
