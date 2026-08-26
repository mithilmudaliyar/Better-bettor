"""Section 13 safeguards, and the two things that must not be true.

The load-bearing test here is `test_no_paper_losing_streak_can_pause_a_market`.
Section 13 requires paper mode to keep learning through a losing run, and the
easy way to satisfy that on paper while breaking it in fact is to configure the
breakers off. So the test does not check a threshold - it runs 500 straight paper
losses through the real code path and asserts betting is still allowed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from better_bettor import risk
from better_bettor.paper import Result

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


def _exposure(**kwargs) -> risk.Exposure:
    return risk.Exposure(**({"bankroll": 1000.0, "open_stake": 0.0} | kwargs))


def _assess(*, armed: bool, resets: int = 0, **kwargs) -> risk.SafeguardStatus:
    return risk.assess(
        league_key="epl",
        market_key="h2h",
        armed=armed,
        exposure=_exposure(**kwargs),
        now=NOW,
        bankroll_resets=resets,
    )


# --------------------------------------------------------------------------
# The dividing line
# --------------------------------------------------------------------------


def test_mode_comes_from_armed_not_from_phase():
    assert risk.mode_for(armed=False) is risk.Mode.PAPER
    assert risk.mode_for(armed=True) is risk.Mode.REAL


def test_no_paper_losing_streak_can_pause_a_market():
    # 500 losses in a row, all inside today, wiping out the bankroll several
    # times over. Every real-money breaker would have tripped long ago.
    settled = tuple((NOW - timedelta(minutes=i), -50.0) for i in range(500))
    status = _assess(
        armed=False,
        settled=settled,
        recent_results=(Result.LOST,) * 500,
        open_stake=999_999.0,
    )
    assert status.mode is risk.Mode.PAPER
    assert status.breakers == ()
    assert status.may_bet is True


def test_the_same_losses_pause_an_armed_market():
    settled = tuple((NOW - timedelta(minutes=i), -50.0) for i in range(500))
    status = _assess(armed=True, settled=settled, recent_results=(Result.LOST,) * 500)
    assert status.may_bet is False
    tripped = {b.name for b in status.blocked_by}
    assert {"daily loss limit", "weekly loss limit", "consecutive losses"} <= tripped


def test_a_clean_armed_market_may_bet():
    status = _assess(armed=True, open_stake=10.0, recent_results=(Result.WON,))
    assert status.may_bet is True
    assert all(b.tripped is False for b in status.breakers)


# --------------------------------------------------------------------------
# Unmeasurable is not safe
# --------------------------------------------------------------------------


def test_unknown_bankroll_blocks_rather_than_reading_as_within_limits():
    status = _assess(armed=True, bankroll=None, open_stake=0.0)
    money_breakers = [b for b in status.breakers if b.name != "consecutive losses"]
    assert all(b.tripped is None for b in money_breakers)
    assert all(b.blocks for b in money_breakers)
    assert status.may_bet is False


def test_none_is_not_false():
    assert risk.Breaker("x", None, "").blocks
    assert not risk.Breaker("x", False, "").blocks


# --------------------------------------------------------------------------
# Streaks and windows
# --------------------------------------------------------------------------


def test_a_void_neither_breaks_nor_extends_a_streak():
    assert risk.consecutive_losses((Result.LOST, Result.VOID, Result.LOST)) == 2
    assert risk.consecutive_losses((Result.LOST, Result.WON, Result.LOST)) == 1
    assert risk.consecutive_losses((Result.VOID, Result.VOID)) == 0
    assert risk.consecutive_losses(()) == 0


def test_wins_inside_the_window_offset_the_losses():
    settled = (
        (NOW - timedelta(hours=1), -100.0),
        (NOW - timedelta(hours=2), -100.0),
        (NOW - timedelta(hours=3), +250.0),
    )
    assert risk.losses_within(settled, now=NOW, window=timedelta(days=1)) == 0.0


def test_losses_outside_the_window_are_dropped():
    settled = ((NOW - timedelta(days=3), -500.0),)
    assert risk.losses_within(settled, now=NOW, window=timedelta(days=1)) == 0.0
    assert risk.losses_within(settled, now=NOW, window=timedelta(days=7)) == 500.0


def test_a_market_losing_daily_but_not_weekly_trips_only_the_day():
    # 60 units down today against a 50-unit daily cap, but up over the week.
    settled = ((NOW - timedelta(hours=1), -60.0), (NOW - timedelta(days=4), +260.0))
    by_name = {b.name: b.tripped for b in _assess(armed=True, settled=settled).breakers}
    assert by_name["daily loss limit"] is True
    assert by_name["weekly loss limit"] is False


# --------------------------------------------------------------------------
# Sizing
# --------------------------------------------------------------------------


def test_real_money_stake_cap_is_stricter_than_the_paper_cap():
    from better_bettor.paper import MAX_STAKE_FRACTION

    bankroll = 1000.0
    assert risk.real_money_stake_cap(bankroll=bankroll) < bankroll * MAX_STAKE_FRACTION


# --------------------------------------------------------------------------
# The panel
# --------------------------------------------------------------------------


def test_paper_panel_says_not_applicable_rather_than_showing_all_clear():
    rendered = risk.render([_assess(armed=False, resets=3)])
    assert "no circuit breakers apply" in rendered
    assert "3 bankroll reset(s)" in rendered
    # No breaker line at all, rather than a row of reassuring ones.
    assert "TRIPPED" not in rendered


def test_real_panel_names_the_tripped_breaker():
    rendered = risk.render([_assess(armed=True, recent_results=(Result.LOST,) * 10)])
    assert "TRIPPED" in rendered
    assert "consecutive losses" in rendered
    assert "PAUSED" in rendered


def test_empty_panel_is_not_an_all_clear():
    assert risk.render([]) == "No markets to report on."
