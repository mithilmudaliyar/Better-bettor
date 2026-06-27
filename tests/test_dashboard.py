"""Section 18's dashboard, and the disagreement it exists to display.

The load-bearing test is `test_a_losing_market_can_have_the_better_hit_rate`.
Section 18's whole premise is that win rate and profitability disagree, so the
test builds two markets where they disagree in opposite directions and asserts
the two panels rank them oppositely. A dashboard that quietly derived one from
the other would still render - it would just be wrong in the one way this
section is written to prevent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import count

import pytest

from better_bettor import buckets, dashboard, risk
from better_bettor.paper import Result
from better_bettor.registry import League, MarketSpec, Registry

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


_events = count(1)


def _row(
    *,
    probability: float,
    price: float,
    result: Result,
    stake: float = 1.0,
    event: str | None = None,
    outcome: str = "Home",
    market: str = "h2h",
):
    """One settled prediction, on its own fixture unless told otherwise.

    A fresh `event_key` per call because that is what these tests mean by
    "another bet". Two rows on ONE fixture and outcome are the same outcome
    observed twice, which the standings now count once - pass `event=` to build
    that case deliberately.
    """
    if result is Result.WON:
        returned = stake * price
    elif result is Result.VOID:
        returned = stake
    else:
        returned = 0.0
    return {
        "event_key": event or f"epl:2026-01-01:home{next(_events)}:away",
        "market_key": market,
        "outcome_name": outcome,
        "predicted_probability": probability,
        "odds_at_prediction": price,
        "stake": stake,
        "result": result.value,
        "returned": returned,
    }


def _registry() -> Registry:
    return Registry(
        leagues={
            "epl": League(
                key="epl",
                sport="soccer",
                display_name="Premier League",
                provider_keys={},
                markets=(
                    MarketSpec(
                        key="h2h",
                        display_name="Match Odds",
                        clv_measurable=True,
                        in_play=False,
                    ),
                ),
                team_aliases={},
            )
        },
        odds_providers={},
        stats_providers={},
        news_providers={},
    )


# --------------------------------------------------------------------------
# The disagreement
# --------------------------------------------------------------------------


def test_a_losing_market_can_have_the_better_hit_rate():
    # Section 18's own example, and its mirror.
    #   longshots: 10 wins at 3.00, 10 losses -> 50% hit rate, +10 units
    #   chalk:     18 wins at 1.05, 2 losses  -> 90% hit rate, -1.1 units
    longshots = [_row(probability=0.5, price=3.0, result=Result.WON) for _ in range(10)]
    longshots += [_row(probability=0.5, price=3.0, result=Result.LOST) for _ in range(10)]
    chalk = [_row(probability=0.9, price=1.05, result=Result.WON) for _ in range(18)]
    chalk += [_row(probability=0.9, price=1.05, result=Result.LOST) for _ in range(2)]

    standings = dashboard.leaderboard({"longshots": longshots, "chalk": chalk})
    by_key = {s.key: s for s in standings}

    assert by_key["chalk"].hit_rate == 0.9
    assert by_key["longshots"].hit_rate == 0.5
    assert by_key["longshots"].units_net == 10.0
    assert by_key["chalk"].units_net < 0

    # The leaderboard ranks on money, so the worse hit rate leads.
    assert standings[0].key == "longshots"


def test_the_worked_example_produces_the_numbers_section_18_states():
    rows = [_row(probability=0.5, price=3.0, result=Result.WON) for _ in range(10)]
    rows += [_row(probability=0.5, price=3.0, result=Result.LOST) for _ in range(10)]
    s = dashboard.leaderboard({"m": rows})[0]
    assert s.hit_rate == 0.5
    assert s.units_net == 10.0
    assert s.roi == 0.5


def test_the_hit_rate_panel_contains_no_money():
    rows = [_row(probability=0.5, price=3.0, result=Result.WON) for _ in range(3)]
    panel = dashboard.hit_rate_panel(dashboard.leaderboard({"m": rows}))
    assert "win %" in panel
    for word in ("unit", "ROI", "staked", "net"):
        assert word not in panel


def test_the_unit_panel_carries_the_worked_example_verbatim():
    panel = dashboard.unit_pnl_panel([])
    assert "10 x (3.00 - 1) = +20 units" in panel
    assert "Net +10 units on a 50% hit rate" in panel


def test_the_unit_panel_contains_no_win_counts():
    rows = [_row(probability=0.5, price=3.0, result=Result.WON) for _ in range(3)]
    panel = dashboard.unit_pnl_panel(dashboard.leaderboard({"m": rows}))
    assert "won" not in panel and "lost" not in panel


# --------------------------------------------------------------------------
# Absent is not zero
# --------------------------------------------------------------------------


def test_a_phase_a_market_has_a_hit_rate_and_no_roi():
    # Zero-stake shadow predictions: observed, never wagered.
    rows = [_row(probability=0.5, price=3.0, result=Result.WON, stake=0.0) for _ in range(4)]
    rows += [_row(probability=0.5, price=3.0, result=Result.LOST, stake=0.0) for _ in range(4)]
    s = dashboard.leaderboard({"epl/h2h": rows})[0]
    assert s.hit_rate == 0.5
    assert s.roi is None
    assert "no stakes" in dashboard.unit_pnl_panel([s])


def test_a_market_with_no_stakes_sorts_below_a_losing_one():
    # None must not sort as zero, or every Phase A market outranks every losing
    # Phase B one and the ordering reads as a ranking it is not.
    unstaked = [_row(probability=0.5, price=3.0, result=Result.WON, stake=0.0)]
    losing = [_row(probability=0.5, price=3.0, result=Result.LOST)]
    standings = dashboard.leaderboard({"unstaked": unstaked, "losing": losing})
    assert [s.key for s in standings] == ["losing", "unstaked"]


def test_all_voids_gives_no_hit_rate_rather_than_zero():
    rows = [_row(probability=0.5, price=3.0, result=Result.VOID) for _ in range(5)]
    s = dashboard.leaderboard({"m": rows})[0]
    assert s.hit_rate is None
    assert s.voids == 5


def test_an_empty_calibration_panel_does_not_claim_perfect_calibration():
    panel = dashboard.calibration_panel([])
    assert "not 'perfectly calibrated'" in panel
    assert "0.0%" not in panel


def test_the_calibration_panel_shows_the_gap_it_measures():
    # Says 90%, happens 50% of the time.
    rows = [_row(probability=0.9, price=1.1, result=Result.WON) for _ in range(5)]
    rows += [_row(probability=0.9, price=1.1, result=Result.LOST) for _ in range(5)]
    panel = dashboard.calibration_panel(rows)
    assert "90.0%" in panel, "a rate is a percentage"
    assert "50.0%" in panel
    # ...and their DIFFERENCE is points. Rendered as "-40.0%" it invites a
    # reader to take it for a relative error rather than forty points of
    # probability, which is the same mistake the odds-bucket table made.
    assert "-40.0pp" in panel
    assert "-40.0%" not in panel


def test_voids_do_not_enter_the_calibration_panel():
    rows = [_row(probability=0.5, price=2.0, result=Result.VOID) for _ in range(5)]
    assert "not 'perfectly calibrated'" in dashboard.calibration_panel(rows)


# --------------------------------------------------------------------------
# Roll-ups
# --------------------------------------------------------------------------


def test_sport_grouping_comes_from_the_registry():
    rows = [_row(probability=0.5, price=2.0, result=Result.WON)]
    grouped = dashboard.group_by_sport({("epl", "h2h"): rows}, _registry())
    assert list(grouped) == ["soccer"]


def test_an_unregistered_league_is_labelled_not_dropped():
    rows = [_row(probability=0.5, price=2.0, result=Result.WON)]
    grouped = dashboard.group_by_sport({("kabaddi", "h2h"): rows}, _registry())
    assert list(grouped) == ["unregistered:kabaddi"]
    # Dropping it would make the roll-up disagree with the per-market panels.
    assert len(grouped["unregistered:kabaddi"]) == 1


def test_market_type_grouping_pools_across_leagues():
    rows = [_row(probability=0.5, price=2.0, result=Result.WON)]
    grouped = dashboard.group_by_market_type(
        {("epl", "h2h"): rows, ("la_liga", "h2h"): rows, ("epl", "totals"): rows}
    )
    assert sorted(grouped) == ["h2h", "totals"]
    assert len(grouped["h2h"]) == 2


# --------------------------------------------------------------------------
# What cannot be shown
# --------------------------------------------------------------------------


def test_the_behavioural_panel_says_blocked_rather_than_rendering_placeholders():
    panel = dashboard.behavioural_panel()
    assert "Blocked" in panel
    assert "betting splits" in panel
    assert "pending rather than faked" in panel


# --------------------------------------------------------------------------
# The whole report
# --------------------------------------------------------------------------


def _safeguard() -> risk.SafeguardStatus:
    return risk.assess(
        league_key="epl",
        market_key="h2h",
        armed=False,
        exposure=risk.Exposure(bankroll=1000.0, open_stake=0.0),
        now=NOW,
    )


def test_the_report_renders_every_required_panel():
    rows = [_row(probability=0.6, price=2.0, result=Result.WON) for _ in range(4)]
    rows += [_row(probability=0.6, price=2.0, result=Result.LOST) for _ in range(4)]
    report = dashboard.render(
        market_statuses=[],
        rows_by_market={("epl", "h2h"): rows},
        registry=_registry(),
        safeguards=[_safeguard()],
        bucket_stats=buckets.summarize(buckets.bets_from_paper(rows))[0],
        now=NOW,
    )
    for heading in (
        "PHASE STATUS",
        "RAW HIT RATE",
        "UNIT-BASED P&L",
        "CROSS-SPORT / CROSS-MARKET LEADERBOARD",
        "ODDS BUCKETS",
        "CALIBRATION / RELIABILITY",
        "SAFEGUARDS",
        "POPULATION BETTOR BEHAVIOUR",
    ):
        assert heading in report, f"missing panel: {heading}"


def test_bets_no_bucket_covered_are_reported_rather_than_dropped():
    # `buckets.summarize` returns the uncovered count precisely so it cannot be
    # swallowed; the dashboard has to carry it or the table describes a strategy
    # nobody ran.
    report = dashboard.render(
        market_statuses=[],
        rows_by_market={},
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
        bucket_uncovered=7,
        now=NOW,
    )
    assert "7" in report


def test_the_safeguard_panel_reports_paper_mode_because_nothing_is_armed():
    report = dashboard.render(
        market_statuses=[],
        rows_by_market={},
        registry=_registry(),
        safeguards=[_safeguard()],
        bucket_stats=[],
        now=NOW,
    )
    assert "no circuit breakers apply" in report
    assert "TRIPPED" not in report


def test_the_calibration_curve_is_built_from_observations_not_rows():
    """The row-versus-observation defect in the panel where it matters most.

    `predict` re-logs an outcome whenever its price moves, so a curve built
    from rows is weighted by how volatile each fixture was rather than by how
    often the model was right - and Phase A's exit is graded on calibration.
    CLAUDE.md called this "the worse half" of that defect and fixed it in
    `status` and in `_standing`; the calibration panel kept reading rows.

    Measured on the live board when this was found: the panel summed to n=22
    against a hit-rate panel reporting 8 bets, and the observed rate in one
    band read 88.9% where the observations said 66.7%.
    """
    # One fixture whose price moved four times, and one seen once.
    volatile = [
        _row(probability=0.55, price=2.0, result=Result.WON, event="epl:vol", stake=0.0)
        for _ in range(4)
    ]
    quiet = [
        _row(probability=0.25, price=4.0, result=Result.LOST, event="epl:quiet", stake=0.0)
    ]

    report = dashboard.render(
        market_statuses=[],
        rows_by_market={("epl", "h2h"): volatile + quiet},
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
        now=NOW,
    )

    band = next(line for line in report.splitlines() if line.startswith("  50%-60%"))
    assert band.split()[1] == "1", (
        f"one outcome observed four times is one observation: {band}"
    )
    # And the panel agrees with the hit-rate panel, which is the disagreement
    # this module's docstring says a dashboard must never produce.
    bets = next(line for line in report.splitlines() if line.startswith("  epl/h2h"))
    assert bets.split()[1] == "2"


def test_pooling_markets_does_not_merge_two_bets_on_one_fixture():
    """One fixture can carry an outcome name in more than one market.

    The calibration panel pools every market on the report, so the market is
    part of an outcome's identity. Left out, the second prediction vanishes -
    and it would look exactly like correct deduplication.
    """
    rows = {
        ("epl", "h2h"): [
            _row(
                probability=0.55, price=2.0, result=Result.WON,
                event="epl:shared", outcome="Over", market="h2h", stake=0.0,
            )
        ],
        ("epl", "totals"): [
            _row(
                probability=0.55, price=2.0, result=Result.LOST,
                event="epl:shared", outcome="Over", market="totals", stake=0.0,
            )
        ],
    }

    report = dashboard.render(
        market_statuses=[],
        rows_by_market=rows,
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
        now=NOW,
    )

    band = next(line for line in report.splitlines() if line.startswith("  50%-60%"))
    assert band.split()[1] == "2", f"two markets, two predictions: {band}"


def test_an_empty_report_states_that_nothing_has_been_observed():
    report = dashboard.render(
        market_statuses=[],
        rows_by_market={},
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
        now=NOW,
    )
    assert "No market has been observed yet" in report
    assert "Nothing settled yet" in report


def test_the_hit_rate_panel_agrees_with_status_about_one_metric():
    """The disagreement this fix removes, on the numbers it produced live.

    `predict` re-logs an outcome whenever its price moves, so the settled log
    holds several rows per outcome. Counting rows put 40.0% (8 of 20) in the
    hit-rate panel while `status` reported 33.3% (2 of 6) for the same market
    on the same screen. A dashboard that computes a metric its own way
    eventually disagrees with the thing that promotes on it, and then the
    interesting question is which one is lying.
    """
    same = "epl:2026-01-01:fulham:chelsea"
    rows = [
        _row(probability=0.5, price=2.0, result=Result.WON, event=same, stake=0.0),
        _row(probability=0.5, price=2.1, result=Result.WON, event=same, stake=0.0),
        _row(probability=0.5, price=2.2, result=Result.WON, event=same, stake=0.0),
        _row(probability=0.5, price=3.0, result=Result.LOST, stake=0.0),
    ]

    standing = dashboard.leaderboard({"epl/h2h": rows})[0]

    assert standing.bets == 2
    assert standing.hit_rate == 0.5


def test_money_still_counts_every_staked_row():
    """Deduping observations must not dedupe BETS. Two stakes on one outcome at
    two prices are two bets with two real outcomes for the bankroll."""
    same = "epl:2026-01-01:fulham:chelsea"
    rows = [
        _row(probability=0.5, price=2.0, result=Result.WON, event=same, stake=1.0),
        _row(probability=0.5, price=3.0, result=Result.WON, event=same, stake=1.0),
    ]

    standing = dashboard.leaderboard({"epl/h2h": rows})[0]

    assert standing.bets == 1
    assert standing.staked_bets == 2
    assert standing.units_staked == 2.0
    assert standing.units_net == pytest.approx(3.0)



def test_the_pooled_bucket_panel_counts_what_it_pooled_rather_than_claiming_it():
    """`dashboard epl` pooled one league and said it had pooled every one.

    The heading took both keys as literals - "all reported, all reported",
    which stutters and which a reader can take for a league of that name - and
    the honest replacement is not a better literal but a count, because the
    same render serves the bare invocation and the one-league one.
    """
    rows = {("epl", "h2h"): [], ("epl", "totals"): []}
    text = dashboard.render(
        market_statuses=[],
        rows_by_market=rows,
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
    )
    assert "pooled across 1 league(s) and 2 market(s)" in text
    assert "all reported, all reported" not in text


def test_the_dashboard_roi_and_the_gate_roi_are_the_same_number():
    """The disagreement this module's docstring exists to prevent, on money.

    `gate.ledger_from` excludes voids from ROI - "a returned stake is not a
    resolved wager, and Section 12 keeps it as a distinct settlement state
    precisely so it does not get averaged into one". `_standing` filtered on
    stake alone, so a void added to the denominator and nothing to the
    numerator and dragged ROI toward zero.

    Ten bets returning +2 units alongside ten voids read +20.0% at the gate and
    +10.0% here - one market, one screen, and the gate is the side that
    promotes. Invisible while Phase A stakes nothing; it fires on the first
    void of Phase B.
    """
    from better_bettor.gate import ledger_from

    rows = [
        _row(probability=0.5, price=1.2, result=Result.WON, stake=1.0)
        for _ in range(10)
    ] + [
        _row(probability=0.5, price=2.0, result=Result.VOID, stake=1.0)
        for _ in range(10)
    ]

    standing = dashboard._standing("epl/h2h", rows)
    ledger = ledger_from(rows)

    assert standing.roi == pytest.approx(ledger.profit / ledger.staked)
    assert standing.roi == pytest.approx(0.20)
    assert standing.staked_bets == ledger.bets == 10

    # ...and the voids are still COUNTED, because a count is not money.
    assert standing.voids == 10


def test_the_suspect_panel_leads_with_counts_and_then_the_newest_details():
    """Section 4's log had no reader in the package at all.

    The schema carries a partial index built for exactly that query - `WHERE
    reviewed_at IS NULL` - and nothing ever ran it. 102 genuine entries sat
    unread for two days, and they contained an exchange producing incoherent
    1X2 books that were being averaged into `consensus_prob_*`, plus the
    evidence that the gate's own threshold was mis-scaled.

    Counts say whether to look; only the details say at what.
    """
    at = datetime(2026, 8, 27, 3, 34, tzinfo=UTC)
    out = dashboard.suspect_panel(
        [("outlier_shift", 144, at), ("stale", 7, at)],
        [(at, "the_odds_api", "serie_a:2026-09-06:bologna:sassuolo", "h2h/Draw moved")],
    )

    assert "outlier_shift" in out and "144" in out
    assert "serie_a:2026-09-06:bologna:sassuolo" in out
    assert "nothing sets `reviewed_at`" in out


def test_an_empty_suspect_log_is_not_the_same_as_one_nobody_read():
    """The distinction this whole panel exists because of."""
    found_nothing = dashboard.suspect_panel([], [])
    not_read = dashboard.render(
        market_statuses=[],
        rows_by_market={},
        registry=_registry(),
        safeguards=[],
        bucket_stats=[],
    )

    assert "The gate ran and found nothing" in found_nothing
    assert "Not read in this view" in not_read
