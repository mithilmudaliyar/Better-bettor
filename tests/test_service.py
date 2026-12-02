"""The autopilot toggle, the always-on loop, and the watchdog.

The whole module exists to keep two questions apart - "is the process alive"
and "is work getting done" - so most of what is worth testing here is which
combinations of the two produce which verdict. A single-clock watchdog passes
every happy-path test and then reports a paused service as dead, or a dead one
as paused, which is the only time anybody reads it.
"""

import pathlib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import service
from better_bettor.registry import load_registry
from better_bettor.service import (
    DEFAULT_INTERVAL_SECONDS,
    Health,
    TickResult,
    budget_error,
    health,
    provider_budget_errors,
    render,
    requests_per_hour,
    requests_per_league_tick,
    serve,
    tick,
)
from better_bettor.sources import the_odds_api

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)
FRESH = NOW - timedelta(minutes=10)
# Four hours: past three ticks of the default hourly interval.
STALE = NOW - timedelta(hours=4)


def state(**overrides):
    """A health() call with every clock healthy, ready to be broken one at a time."""
    kwargs = dict(
        enabled=True,
        toggle_set_at=NOW - timedelta(days=1),
        toggle_reason="observation loop",
        last_tick_at=FRESH,
        last_tick_outcome="success",
        last_success_at=FRESH,
        now=NOW,
    )
    kwargs.update(overrides)
    return health(**kwargs)


# --------------------------------------------------------------------------
# The two clocks. These are the load-bearing tests.
# --------------------------------------------------------------------------


def test_paused_service_is_not_dead():
    """Toggle off but still heartbeating is PAUSED, and PAUSED is healthy.

    The failure this prevents: a watchdog reading only successful ticks sees
    nothing succeeding and reports a fault, so someone restarts a loop that is
    doing exactly what it was told.
    """
    h = state(enabled=False, last_tick_outcome="skipped", last_success_at=STALE)

    assert h.state is Health.PAUSED
    assert h.is_healthy


def test_dead_service_is_not_reported_as_paused():
    """Toggle off AND no heartbeat is DEAD, not PAUSED.

    The mirror of the test above, and the more dangerous direction: reporting
    this as PAUSED promises the loop will resume when the toggle is flipped,
    and it will not - there is nothing running to notice.
    """
    h = state(enabled=False, last_tick_at=STALE, last_success_at=STALE)

    assert h.state is Health.DEAD
    assert not h.is_healthy
    assert "flipping the toggle will not bring it back" in render(h, now=NOW)


def test_alive_but_never_succeeding_is_failing():
    """Ticking with nothing landing is FAILING - neither RUNNING nor DEAD."""
    h = state(last_tick_outcome="failed", last_success_at=STALE)

    assert h.state is Health.FAILING
    assert not h.is_healthy


def test_never_started_is_distinct_from_stale():
    """No tick ever is NEVER_STARTED. Stale implies it used to run."""
    h = state(last_tick_at=None, last_tick_outcome=None, last_success_at=None)

    assert h.state is Health.NEVER_STARTED
    assert render(h, now=NOW).count("never") >= 2


def test_healthy_loop_reads_running():
    assert state().state is Health.RUNNING


def test_both_clocks_are_rendered_separately():
    """Two questions, two lines. One line would have to pick which to answer."""
    lines = render(state(last_success_at=STALE, last_tick_outcome="failed"), now=NOW)

    assert "process alive" in lines
    assert "work landing" in lines


def test_a_toggle_never_set_says_so():
    """Never set is not the same as turned off, and the readout says which."""
    h = state(enabled=False, toggle_set_at=None, toggle_reason=None)

    assert "never set" in render(h, now=NOW)


# --------------------------------------------------------------------------
# Rate-limit budgeting (Section 22)
# --------------------------------------------------------------------------

PROVIDERS = ("cloudbet", "the_odds_api", "odds_api_io")


def test_nine_leagues_hourly_exceeds_the_free_plan():
    """The configuration CLAUDE.md warns about must actually be refused.

    Costing every provider at one request per league puts this at 27/hour and
    inside the budget. odds-api.io fetches one /odds call per priced event, so
    the real figure clears 100 - and a guard that passes the case its own
    documentation flags is worse than no guard, because it is trusted.
    """
    rate = requests_per_hour(
        leagues=9, providers=PROVIDERS, interval_seconds=DEFAULT_INTERVAL_SECONDS
    )

    assert rate > service.DEFAULT_REQUESTS_PER_HOUR
    assert budget_error(rate, service.DEFAULT_REQUESTS_PER_HOUR, interval_seconds=3600)


def test_one_league_hourly_fits():
    rate = requests_per_hour(
        leagues=1, providers=PROVIDERS, interval_seconds=DEFAULT_INTERVAL_SECONDS
    )

    assert budget_error(rate, service.DEFAULT_REQUESTS_PER_HOUR, interval_seconds=3600) is None


def test_the_refusal_names_an_interval_that_would_fit():
    """Advice that does not solve the problem is not advice."""
    rate = requests_per_hour(leagues=9, providers=PROVIDERS, interval_seconds=3600)
    message = budget_error(rate, 100, interval_seconds=3600)
    suggested = int(message.split("--interval ")[1].rstrip("."))

    assert requests_per_hour(leagues=9, providers=PROVIDERS, interval_seconds=suggested) <= 100


def test_a_zero_interval_is_rejected_rather_than_dividing_by_zero():
    with pytest.raises(ValueError):
        requests_per_hour(leagues=1, providers=PROVIDERS, interval_seconds=0)


def test_a_call_billed_per_market_is_charged_per_market():
    """One HTTP call is not one unit of quota, and the-odds-api is where it bites.

    It bills (regions x markets), so widening DEFAULT_MARKETS multiplies the
    cost of a request the guard was counting as one. Probed against
    x-requests-remaining on 2026-08-26: markets="h2h" cost 1 credit,
    markets="h2h,totals" cost 2. The multiplier is derived from the connector's
    own constants, so this asserts the derivation, not a copied literal.
    """
    expected = len(the_odds_api.DEFAULT_REGIONS.split(",")) * len(
        the_odds_api.DEFAULT_MARKETS.split(",")
    )

    assert service.CREDITS_PER_CALL["the_odds_api"] == expected
    assert requests_per_league_tick(["the_odds_api"]) == expected
    # cloudbet bills per request, so it must NOT pick up the multiplier.
    assert requests_per_league_tick(["cloudbet"]) == 1


def test_the_configured_cadence_pays_for_the_registered_leagues_and_markets():
    """The link that broke, pinned.

    Widening the connector's markets doubled what a tick costs and nothing in
    the suite noticed - the configured cadence was one the monthly cap could no
    longer pay for. Widen DEFAULT_MARKETS, add a league, or speed the loop up
    without checking, and this fails naming the quota it would overrun.
    """
    registry = load_registry()

    errors = service.provider_budget_errors(
        leagues=len(registry.leagues),
        providers=registry.odds_providers,
        interval_seconds=service.CONFIGURED_INTERVAL_SECONDS,
    )

    assert not errors, chr(10).join(errors)


def test_the_supervisor_does_not_carry_its_own_copy_of_the_cadence():
    """One source of truth, enforced.

    Passing --interval from the shell made the cadence a number every reader of
    the loop's health had to be told separately - `status` was, `dashboard` was
    not, and it reported a healthy 28-hour loop as three hours stale. The
    supervisor must take the constant, not restate it.
    """
    supervisor = (
        pathlib.Path(__file__).resolve().parents[1] / "run-service.cmd"
    ).read_text(encoding="utf-8")
    commands = [
        line
        for line in supervisor.splitlines()
        if line.strip() and not line.upper().startswith(("REM", "@ECHO"))
    ]

    assert not any("--interval" in line for line in commands), commands


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


class FakeDB:
    """Records what the loop wrote, and answers the toggle.

    `enabled=None` models an empty autopilot_log - the toggle has never been
    flipped, which is a different fact from having been turned off.
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.runs: list[dict] = []

    def autopilot_state(self, _conn):
        if self.enabled is None:
            return None
        return (self.enabled, NOW - timedelta(days=1), "test")

    def record_run(self, _conn, **kwargs):
        self.runs.append(kwargs)


def fake_league(*markets):
    return type("L", (), {"markets": tuple(type("M", (), {"key": m})() for m in markets)})()


class FakeRegistry:
    def __init__(self, **leagues):
        self.leagues = leagues


def step(name, *, ok=True, summary="ok", error=None):
    return type("S", (), {"name": name, "summary": summary, "ok": ok, "error": error})()


@pytest.fixture
def loop(monkeypatch):
    """Patch db and cycle out from under the loop. Returns (fakedb, calls)."""
    fake = FakeDB()
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_cycle(league, *, markets):
        calls.append((league, tuple(markets)))
        return [step("ingest")]

    monkeypatch.setattr("better_bettor.storage.db.autopilot_state", fake.autopilot_state)
    monkeypatch.setattr("better_bettor.storage.db.record_run", fake.record_run)
    monkeypatch.setattr("better_bettor.cycle.run", fake_cycle)
    return fake, calls


def test_autopilot_off_runs_no_cycle_at_all(loop):
    """Off means off - not "runs and discards". A cycle that ran would spend
    the provider quota the toggle was flipped off to stop spending."""
    fake, calls = loop
    fake.enabled = False

    results = tick(None, FakeRegistry(epl=fake_league("h2h")), ["epl"], now=NOW)

    assert calls == []
    assert [r.outcome for r in results] == ["skipped"]


def test_a_paused_loop_still_records_a_heartbeat(loop):
    """The row that makes PAUSED distinguishable from DEAD."""
    fake, _ = loop
    fake.enabled = False

    tick(None, FakeRegistry(epl=fake_league("h2h")), ["epl"], now=NOW)

    assert [r["outcome"] for r in fake.runs] == ["skipped"]
    assert fake.runs[0]["provider"] == service.SERVICE_PROVIDER


def test_a_toggle_that_was_never_set_reads_off_not_on(loop):
    """Absent is off. A default-on autopilot would start itself, which Section
    2 forbids outright."""
    fake, calls = loop
    fake.enabled = None

    results = tick(None, FakeRegistry(epl=fake_league("h2h")), ["epl"], now=NOW)

    assert calls == []
    assert "never been turned on" in results[0].detail


def test_every_league_and_market_gets_a_turn(loop):
    _, calls = loop
    registry = FakeRegistry(epl=fake_league("h2h", "totals"), la_liga=fake_league("h2h"))

    tick(None, registry, ["epl", "la_liga"], now=NOW)

    assert calls == [("epl", ("h2h", "totals")), ("la_liga", ("h2h",))]


def test_the_board_is_ingested_once_per_league_not_once_per_market(loop):
    """The regression test for a bug a live run found and 529 tests did not.

    Calling the cycle per market re-ingests the same board per market: a
    six-market EPL turn fetched it six times and exhausted odds-api.io's
    hourly allowance inside one tick, while the rate-limit guard was counting
    one. One call carrying every market is what makes the guard's arithmetic
    true, so the count of calls is the thing worth asserting.
    """
    _, calls = loop

    tick(None, FakeRegistry(epl=fake_league("h2h", "totals")), ["epl"], now=NOW)

    assert len(calls) == 1
    assert calls[0][1] == ("h2h", "totals")


def test_a_market_with_no_model_is_not_run_and_not_called_a_failure(loop):
    """Section 6's catalog is broader than the model factory on purpose.

    A live tick recorded four of six EPL markets as *failed* because the
    registry lists Cloudbet's native market names and `predict` raises KeyError
    on them. Failed reads as a broken pipeline; the truth is a catalog entry
    nothing has been built for yet, and the two send a reader to different
    places.
    """
    _, calls = loop
    league = fake_league("h2h", "soccer.asian_handicap/period=ft", "totals")

    results = tick(None, FakeRegistry(epl=league), ["epl"], now=NOW)

    assert calls == [("epl", ("h2h", "totals"))]
    assert results[0].outcome == "success"


def test_a_league_with_no_modelled_market_still_ingests_its_board(loop):
    """Route 2 for a sport with no free historical odds (NBA, 2026-12-02):
    the archive that cannot be bought is accumulated by ingesting the live
    board. Skipping the league, as this used to, would accumulate nothing -
    so it gets a cycle with no markets, which ingests and predicts nothing."""
    _, calls = loop
    league = fake_league("moneyline")

    results = tick(None, FakeRegistry(nba=league), ["nba"], now=NOW)

    assert calls == [("nba", ())]
    assert results[0].outcome == "success"


def test_coverage_names_the_markets_it_will_not_cover(loop):
    """Silently covering two of six looks identical to covering all six."""
    league = fake_league("h2h", "soccer.asian_handicap/period=ft")

    report = service.coverage_report(FakeRegistry(epl=league), ["epl"])

    assert "1/2" in report
    assert "soccer.asian_handicap/period=ft" in report


def test_a_crashing_cycle_does_not_end_the_tick(loop, monkeypatch):
    """The unattended-loop rule: one league's outage must not take the rest
    down with it, and must be recorded as a failure rather than as a quiet turn
    that found nothing."""
    fake, _ = loop

    def explode(league, *, markets):
        if league == "epl":
            raise RuntimeError("provider down")
        return [step("ingest")]

    monkeypatch.setattr("better_bettor.cycle.run", explode)
    registry = FakeRegistry(epl=fake_league("h2h"), la_liga=fake_league("h2h"))

    results = tick(None, registry, ["epl", "la_liga"], now=NOW)

    assert [r.outcome for r in results] == ["failed", "success"]
    assert "provider down" in results[0].detail
    assert [r["outcome"] for r in fake.runs] == ["failed", "success"]


def test_a_failed_step_is_recorded_as_failed_not_as_an_empty_turn(loop, monkeypatch):
    """cycle's own rule, carried up a level: a step that failed is never
    summarised as a step that found nothing."""
    fake, _ = loop

    def half_failing(_league, *, markets):
        return [
            step("ingest"),
            step(
                "predict",
                ok=False,
                summary="did not run",
                error="SourceUnavailable: 429\ntraceback...",
            ),
        ]

    monkeypatch.setattr("better_bettor.cycle.run", half_failing)

    results = tick(None, FakeRegistry(epl=fake_league("h2h")), ["epl"], now=NOW)

    assert results[0].outcome == "failed"
    assert "SourceUnavailable" in results[0].detail
    assert fake.runs[0]["outcome"] == "failed"


def test_an_unregistered_league_fails_loudly_rather_than_silently(loop):
    fake, calls = loop

    results = tick(None, FakeRegistry(epl=fake_league("h2h")), ["atlantis"], now=NOW)

    assert calls == []
    assert results[0].outcome == "failed"
    assert fake.runs[0]["outcome"] == "failed"


@contextmanager
def fake_connect(*_a, **_k):
    yield object()


def test_serve_keeps_ticking_when_every_tick_fails(monkeypatch):
    """500 consecutive failing ticks and the loop is still going.

    An always-on service whose failure mode is exiting is not always-on, and
    the moment it matters is a provider outage - exactly when every tick fails.
    """
    ticks = {"n": 0}

    def failing_tick(*_a, **_k):
        ticks["n"] += 1
        if ticks["n"] >= 500:
            raise KeyboardInterrupt  # ends the test, not the mechanism
        return [TickResult("epl", ("h2h",), "failed", "provider down")]

    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    # Never ticked, so the cadence gate is open and every turn reaches `tick`.
    # Without this the loop would fail on the gate's read instead of on the
    # tick, and the test would pass while measuring the wrong failure.
    monkeypatch.setattr("better_bettor.storage.db.last_successful_tick", lambda *_a: None)
    monkeypatch.setattr(service, "tick", failing_tick)

    with pytest.raises(KeyboardInterrupt):
        serve(["epl"], interval_seconds=0, registry=FakeRegistry(), sleep=lambda _s: None)

    assert ticks["n"] == 500


def test_serve_once_runs_exactly_one_tick(monkeypatch):
    ticks = {"n": 0}

    def one_tick(*_a, **_k):
        ticks["n"] += 1
        return [TickResult("epl", ("h2h",), "success", "ok")]

    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    monkeypatch.setattr(service, "tick", one_tick)

    assert serve(["epl"], once=True, registry=FakeRegistry(), sleep=lambda _s: None) == 0
    assert ticks["n"] == 1


def test_a_restart_inside_the_cadence_does_not_spend_a_tick(monkeypatch):
    """The quota guard budgets requests/interval; a restart ignores the interval.

    `serve` ticked as its first act, unconditionally, and the supervisor starts
    it at every logon - so on a machine switched off overnight the real cadence
    was "once per logon". Measured before the fix: eleven `serve` starts in two
    days and the-odds-api quota 470 -> 319, against a budget of ~31 for that
    span. Phase 10's monthly-cap defect from the other side: there the loop
    passed an hourly bar and overran a monthly cap, here it passes the monthly
    bar and overruns it anyway because the divisor was never enforced.
    """
    ticks = {"n": 0}
    slept: list[float] = []
    runs: list[dict] = []

    def counting_tick(*_a, **_k):
        ticks["n"] += 1
        return [TickResult("epl", ("h2h",), "success", "ok")]

    def stop_after_one_sleep(seconds):
        slept.append(seconds)
        raise KeyboardInterrupt

    eight_hours_ago = datetime.now(UTC) - timedelta(hours=8)
    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    monkeypatch.setattr(
        "better_bettor.storage.db.last_successful_tick", lambda *_a: eight_hours_ago
    )
    monkeypatch.setattr(
        "better_bettor.storage.db.record_run", lambda _c, **kw: runs.append(kw)
    )
    monkeypatch.setattr(service, "tick", counting_tick)

    with pytest.raises(KeyboardInterrupt):
        serve(
            ["epl"],
            interval_seconds=100_800,
            registry=FakeRegistry(),
            sleep=stop_after_one_sleep,
        )

    assert ticks["n"] == 0, "a restart 8h into a 28h cadence must not fetch"
    # It waits out the REMAINDER, not a fresh interval - otherwise the loop
    # drifts to up to twice its cadence, which is the opposite overrun. The
    # remainder is now waited in heartbeat-sized pieces, so the claim is pinned
    # on what the loop says is left rather than on one sleep call.
    assert "due in 20.0 h" in runs[0]["detail"]
    assert slept[0] <= service.HEARTBEAT_SECONDS
    # And it says so, for the reason the autopilot pause does: a loop waiting
    # deliberately and a dead loop look identical from outside without a row.
    assert runs and runs[0]["outcome"] == "skipped"
    assert "within cadence" in runs[0]["detail"]


def test_a_loop_waiting_out_its_cadence_still_says_it_is_alive(monkeypatch):
    """The two clocks collapsed into one when the cadence reached 28 hours.

    `serve` slept the whole remainder in a single call, so between ticks it
    wrote nothing at all - which left the liveness bound no choice but to be
    three TICKS, and a loop killed the moment after a tick read RUNNING for the
    next 84 hours. That is the 23-hour silence of 2026-08-25 being invisible on
    the watchdog built because of it.

    So a loop inside its cadence must speak repeatedly without working once.
    """
    ticks = {"n": 0}
    slept: list[float] = []
    runs: list[dict] = []

    def stop_after_three(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    monkeypatch.setattr(
        "better_bettor.storage.db.last_successful_tick",
        lambda *_a: datetime.now(UTC) - timedelta(hours=1),
    )
    monkeypatch.setattr(
        "better_bettor.storage.db.record_run", lambda _c, **kw: runs.append(kw)
    )
    monkeypatch.setattr(
        service, "tick", lambda *_a, **_k: ticks.__setitem__("n", ticks["n"] + 1) or []
    )

    with pytest.raises(KeyboardInterrupt):
        serve(
            ["epl"],
            interval_seconds=100_800,
            registry=FakeRegistry(),
            sleep=stop_after_three,
        )

    assert ticks["n"] == 0, "27 hours short of due - it must not fetch"
    assert len(runs) == 3, "three wakes, three heartbeats"
    assert {r["outcome"] for r in runs} == {"skipped"}
    # And every wake is bounded by the heartbeat, not by the tick cadence.
    assert all(s <= service.HEARTBEAT_SECONDS for s in slept)


def test_a_restart_after_the_cadence_ticks_at_once(monkeypatch):
    """The other half, and the one the 23-hour outage needs: a loop coming back
    to work that is overdue must not wait another full interval for it."""
    ticks = {"n": 0}

    def counting_tick(*_a, **_k):
        ticks["n"] += 1
        raise KeyboardInterrupt

    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    monkeypatch.setattr(
        "better_bettor.storage.db.last_successful_tick",
        lambda *_a: datetime.now(UTC) - timedelta(hours=40),
    )
    monkeypatch.setattr(service, "tick", counting_tick)

    with pytest.raises(KeyboardInterrupt):
        serve(["epl"], interval_seconds=100_800, registry=FakeRegistry(), sleep=lambda _s: None)

    assert ticks["n"] == 1


def test_once_ticks_even_inside_the_cadence(monkeypatch):
    """`service run --once` is a human asking on purpose, and it is the
    documented way to verify a fix against the live board. The gate exists to
    stop unattended restarts spending quota, not to overrule an explicit ask."""
    ticks = {"n": 0}

    def counting_tick(*_a, **_k):
        ticks["n"] += 1
        return [TickResult("epl", ("h2h",), "success", "ok")]

    monkeypatch.setattr("better_bettor.storage.db.connect", fake_connect)
    monkeypatch.setattr(
        "better_bettor.storage.db.last_successful_tick",
        lambda *_a: datetime.now(UTC) - timedelta(minutes=1),
    )
    monkeypatch.setattr(service, "tick", counting_tick)

    assert serve(["epl"], once=True, registry=FakeRegistry(), sleep=lambda _s: None) == 0
    assert ticks["n"] == 1


def test_status_staleness_follows_the_interval_it_is_told(capsys, monkeypatch):
    """A 28-hourly loop must not read DEAD just because status assumed hourly.

    The bound is three ticks; three ticks of *what* is the whole question. Left
    at an unrelated hourly default the readout condemns any loop slower than an
    hour, and a watchdog that is wrong about a healthy service is worse than no
    watchdog at all.

    Since the loop speaks hourly and works every 28 hours, the two clocks carry
    their own bounds: a recent heartbeat with no work yet is a loop waiting out
    its cadence, and the interval decides how long that stays reasonable.
    """
    from better_bettor.storage import db as service_db

    beat = datetime.now(UTC) - timedelta(minutes=2)
    worked = datetime.now(UTC) - timedelta(hours=5)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(service_db, "connect", lambda: _Conn())
    monkeypatch.setattr(service_db, "autopilot_state", lambda conn: (True, worked, "x"))
    monkeypatch.setattr(service_db, "last_tick", lambda conn, p: (beat, "skipped"))
    monkeypatch.setattr(service_db, "last_successful_tick", lambda conn, p: worked)
    monkeypatch.setattr(service_db, "last_reported_revision", lambda conn, p: None)

    # Five hours without work is healthy for the loop that is actually
    # configured, and this is the whole point of the constant: the bare
    # `status` call is the one a human types, and it used to condemn a working
    # loop because its default was an hour that nothing runs at.
    assert service.main(["status"]) == 0
    assert "RUNNING" in capsys.readouterr().out

    # And it still follows an interval it IS told. Told to expect work hourly,
    # five hours without any is FAILING - not DEAD, because the loop is still
    # speaking, and sending someone to restart a live process is the false
    # alarm this whole readout exists to avoid.
    assert service.main(["status", "--interval", "3600"]) == 1
    assert "FAILING" in capsys.readouterr().out

    assert service.main(["status", "--interval", "14400"]) == 0
    assert "RUNNING" in capsys.readouterr().out

    # Silence is the other clock, and no interval excuses it: the loop promises
    # a heartbeat every hour whatever its cadence, so five hours of nothing at
    # all is DEAD however slowly it was meant to work.
    monkeypatch.setattr(service_db, "last_tick", lambda conn, p: (worked, "success"))
    assert service.main(["status"]) == 1
    assert "DEAD" in capsys.readouterr().out


def test_the_watchdog_readout_exits_non_zero_when_it_says_unhealthy(
    capsys, monkeypatch
):
    """A readout nothing but a human can check is not a watchdog.

    `Status.is_healthy` was written with exactly the tri-state this needs -
    PAUSED counts as healthy, because reporting deliberate idleness as a fault
    trains a reader to ignore the indicator - and had no caller. `status`
    returned 0 whatever it printed, so no supervisor, scheduler or shell `||`
    could read it.
    """
    from better_bettor.storage import db as service_db

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(service_db, "connect", lambda: _Conn())
    monkeypatch.setattr(service_db, "last_successful_tick", lambda conn, p: None)
    monkeypatch.setattr(service_db, "last_reported_revision", lambda conn, p: None)
    monkeypatch.setattr(service_db, "last_tick", lambda conn, p: (None, None))

    # Deliberately paused is healthy and must stay exit 0, or the first false
    # alarm teaches whoever wired it up to stop checking.
    paused_at = datetime.now(UTC) - timedelta(minutes=5)
    monkeypatch.setattr(
        service_db, "autopilot_state", lambda conn: (False, paused_at, "maintenance")
    )
    monkeypatch.setattr(
        service_db, "last_tick", lambda conn, p: (paused_at, "skipped")
    )
    assert service.main(["status"]) == 0
    assert "PAUSED" in capsys.readouterr().out

    # Never started is not healthy: nothing is running.
    monkeypatch.setattr(service_db, "autopilot_state", lambda conn: (True, None, None))
    monkeypatch.setattr(service_db, "last_tick", lambda conn, p: (None, None))
    assert service.main(["status"]) == 1
    assert "NEVER STARTED" in capsys.readouterr().out


def test_a_slower_interval_does_not_buy_a_bigger_burst():
    """The provider's window refuses a burst the hourly average waves through.

    Nine leagues is 117 requests fired back to back. At a 4-hour interval that
    averages 29/hour, which the rate bar passes - and odds-api.io still refuses
    at request 101, because its 100/hour is a sliding window rather than an
    allowance to average against. The rate bar alone is the trusted-but-wrong
    guard this module's own comments warn about.
    """
    providers = ["cloudbet", "the_odds_api", "odds_api_io"]
    per_league = requests_per_league_tick(providers)
    per_tick = 9 * per_league
    rate = requests_per_hour(leagues=9, providers=providers, interval_seconds=14400)

    assert rate <= 100, "the average really does fit - that is the trap"
    assert per_tick > 100, "and the burst really does not"

    assert budget_error(rate, 100, interval_seconds=14400) is None
    refusal = budget_error(
        rate, 100, interval_seconds=14400, per_tick=per_tick, per_league=per_league
    )
    assert refusal is not None
    assert "slower --interval does not" in refusal
    # It names a league count that actually fits, rather than just saying no.
    assert f"at most {100 // per_league} league" in refusal


def test_a_monthly_cap_is_not_an_hourly_one():
    """The hourly bar is blind to the-odds-api's calendar month.

    Nine leagues four-hourly is 23 requests/hour - inside any hourly budget -
    and 1,620 against a cap of 500 per month. Left unguarded the loop runs for
    three days and then goes quiet with cloudbet's single book on the board,
    below the three-book minimum `predict` enforces, while the watchdog still
    reports RUNNING because ticks keep landing. Silence that looks like health
    is the failure mode worth a test.
    """
    providers = ["cloudbet", "the_odds_api"]

    rate = requests_per_hour(leagues=9, providers=providers, interval_seconds=14400)
    assert rate < 100, "the hourly bar waves it through - that is the trap"
    assert budget_error(rate, 100, interval_seconds=14400, per_tick=18) is None

    errors = provider_budget_errors(
        leagues=9, providers=providers, interval_seconds=14400
    )
    assert len(errors) == 1, errors
    assert "the_odds_api allows 500 requests per month" in errors[0]

    # cloudbet has no measured cap, so it is not refused - and absence from the
    # table must not read as "unlimited", only as "not measured".
    assert "cloudbet" not in errors[0]
    assert "cloudbet" not in service.PROVIDER_LIMITS

    # The interval it names must actually fit, or the advice is worse than none.
    slower = int(errors[0].split("--interval ")[1].split(",")[0])
    assert provider_budget_errors(
        leagues=9, providers=providers, interval_seconds=slower
    ) == []


def test_the_banner_reports_the_binding_cap_and_not_only_the_slack_one():
    """The guard knew about the month; the output only ever said the hour.

    On the shipped config the startup line reads `1/hour against a budget of
    100` - one per cent of a cap that binds nothing - while the-odds-api sits
    above ninety per cent of the calendar month that actually sets the 28-hour
    cadence. A reader shown the first number concludes there is room for a
    tenth league; the guard would then refuse the loop at startup.

    Phase 10 taught the guard about the monthly window and left the banner
    speaking about the hour, which is this codebase's most repeated shape: a
    fact known in one place and not honoured in the place a human reads.
    """
    registry = load_registry()
    leagues = len(registry.leagues)
    interval = service.CONFIGURED_INTERVAL_SECONDS

    usage = service.provider_usage(
        leagues=leagues, providers=registry.odds_providers, interval_seconds=interval
    )
    binding = max(usage, key=lambda u: u.share)

    assert binding.provider == "the_odds_api"
    assert binding.share > 0.9, "the cap that sets the cadence must read as tight"
    assert f"of {binding.allowed} per month" in binding.line()

    # ...while the sliding-hour bar it used to be reported against says 1%.
    rate = requests_per_hour(
        leagues=leagues,
        providers=registry.odds_providers,
        interval_seconds=interval,
    )
    assert rate / service.DEFAULT_REQUESTS_PER_HOUR < 0.1


def test_the_usage_the_banner_shows_is_the_arithmetic_the_guard_refuses_on():
    """Two readers of one number, so they cannot drift apart.

    A banner computing its own utilisation would eventually disagree with the
    guard that refuses on it, and then the interesting question is which one is
    lying - the objection `dashboard` already answers by composing rather than
    recomputing.
    """
    providers = ["cloudbet", "the_odds_api"]
    for interval in (3600, 14400, 100800, 400000):
        over = [
            u.provider
            for u in service.provider_usage(
                leagues=9, providers=providers, interval_seconds=interval
            )
            if u.over
        ]
        refused = provider_budget_errors(
            leagues=9, providers=providers, interval_seconds=interval
        )
        assert len(over) == len(refused), (interval, over, refused)
        assert all(name in text for name, text in zip(over, refused, strict=True))


def test_the_loop_survives_a_database_that_is_not_up_yet(capsys, monkeypatch):
    """A reboot starts this loop before the container runtime is ready.

    `tick` is resilient per league, but that resilience lives inside a
    connection `serve` could not open - so a loop advertised as surviving 500
    bad ticks died on the first one after every restart, and could not write a
    heartbeat to say so. The retry must be fast: the cause is usually a
    container seconds from ready, and sleeping the full interval through a
    30-second outage wastes most of a day.
    """
    from better_bettor.storage import db as service_db

    attempts = {"n": 0}

    @contextmanager
    def _flaky():
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise OSError("connection refused")
        yield object()

    monkeypatch.setattr(service_db, "connect", _flaky)
    # Never ticked, so the cadence gate is open: this test is about reaching the
    # database at all, not about whether a tick is due once it is reachable.
    monkeypatch.setattr(service_db, "last_successful_tick", lambda *_a: None)
    monkeypatch.setattr(service, "tick", lambda conn, reg, leagues: [])

    slept: list[float] = []
    registry = load_registry()

    assert (
        serve(
            ["epl"],
            interval_seconds=50400,
            once=True,
            registry=registry,
            sleep=slept.append,
        )
        == 1
    ), "a deliberate single tick must report the failure, not swallow it"

    attempts["n"] = 0
    slept.clear()

    calls = {"n": 0}

    def _sleep(seconds):
        slept.append(seconds)
        calls["n"] += 1
        if calls["n"] >= 4:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        serve(
            ["epl"],
            interval_seconds=50400,
            registry=registry,
            sleep=_sleep,
        )

    assert slept[:3] == [service.RETRY_SECONDS] * 3, slept
    # Once the database answers, the loop is off the retry cadence and back on
    # its own - which is the heartbeat, since the tick cadence is longer than
    # one heartbeat and the loop must speak in between.
    assert slept[3] == service.HEARTBEAT_SECONDS
    assert "no tick" in capsys.readouterr().out


def test_the_panel_states_the_cadence_it_graded_against():
    """The reason line above it is a quotation, not the configuration.

    `toggle_reason` is what a human wrote when they flipped the switch, kept
    verbatim by the audit trail - so on the live machine it still reads "at
    14h, the cadence the-odds-api's 500/month allows", from before `totals`
    doubled the per-league cost and moved the loop to 28. Rewriting it would
    falsify the record; printing the configured number beside it is what stops
    the record being read as the configuration.

    It is the single most consequential operating parameter in this system and
    it appeared nowhere a human looks - only implicitly, inside two staleness
    bounds that are multiples of it.
    """
    text = service.render(
        service.health(
            enabled=True,
            toggle_set_at=NOW - timedelta(hours=68),
            toggle_reason="start the nine-league loop at 14h",
            last_tick_at=NOW - timedelta(minutes=25),
            last_tick_outcome="skipped",
            last_success_at=NOW - timedelta(hours=26),
            now=NOW,
            interval_seconds=service.CONFIGURED_INTERVAL_SECONDS,
        ),
        now=NOW,
    )

    assert "cadence          28.0 h between ticks" in text
    assert "at 14h" in text, "the reason stays verbatim - it is the audit trail"


def _panel(**revisions) -> str:
    return service.render(
        service.health(
            enabled=True,
            toggle_set_at=NOW - timedelta(hours=68),
            toggle_reason="start the nine-league loop",
            last_tick_at=NOW - timedelta(minutes=25),
            last_tick_outcome="skipped",
            last_success_at=NOW - timedelta(hours=26),
            now=NOW,
            interval_seconds=service.CONFIGURED_INTERVAL_SECONDS,
            **revisions,
        ),
        now=NOW,
    )


def test_a_loop_running_last_weeks_code_still_reads_RUNNING_everywhere_else():
    """The state, both clocks and the cadence are all correct and all silent.

    A Python process loads its modules once. Every fix committed after it
    started is in the repository and not in the loop, and the ticks keep
    landing through the old bug. Nothing else on this panel can tell.
    """
    text = _panel(running_revision="be71062", checkout_revision="0817ddd")
    assert "state            RUNNING" in text
    assert "RESTART" in text
    assert "be71062" in text and "0817ddd" in text


def test_a_matching_revision_says_so_rather_than_saying_nothing():
    assert "0817ddd, matching this checkout" in _panel(
        running_revision="0817ddd", checkout_revision="0817ddd"
    )


def test_a_loop_that_never_stamped_one_is_not_reported_as_up_to_date():
    """None is not "matching". A loop started before the stamp existed, and a
    loop that is not running at all, both produce None - and neither is
    evidence that the running code is current."""
    text = _panel(running_revision=None, checkout_revision="0817ddd")
    assert "has not said which revision" in text
    assert "matching" not in text


def test_an_unreadable_checkout_is_not_a_mismatch_either():
    text = _panel(running_revision="0817ddd", checkout_revision=None)
    assert "could not be read" in text
    assert "RESTART" not in text


# --------------------------------------------------------------------------
# --if-due: the cadence a crontab cannot hold
# --------------------------------------------------------------------------


def _serve_once(monkeypatch, *, due_in, **kw):
    """`serve` with one tick's worth of database, and no real one."""
    from better_bettor.storage import db as service_db

    ticked = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(service_db, "connect", lambda: _Conn())
    monkeypatch.setattr(service_db, "record_run", lambda *a, **k: None)
    monkeypatch.setattr(service, "_seconds_until_due", lambda *a, **k: due_in)
    monkeypatch.setattr(
        service, "tick", lambda *a, **k: ticked.append(1) or []
    )
    monkeypatch.setattr(service, "coverage_report", lambda *a, **k: "")
    code = service.serve(["epl"], once=True, **kw)
    return code, ticked


def test_a_scheduler_firing_early_does_not_spend_a_tick(monkeypatch):
    """cron cannot express 28 hours.

    Its closest is daily, and daily is 540 the-odds-api credits a month
    against a cap of 500 - the exact overrun this cadence was chosen to avoid.
    So an external schedule fires often and asks the loop whether a tick is
    due, leaving the cadence in the one place that already enforces it.
    """
    code, ticked = _serve_once(monkeypatch, due_in=9.5 * 3600, respect_cadence=True)

    assert ticked == [], "it must not fetch when the cadence says it is not due"
    assert code == 0, "a scheduler firing early is the design, not a failure"


def test_the_scheduler_does_tick_when_the_cadence_is_up(monkeypatch):
    code, ticked = _serve_once(monkeypatch, due_in=0.0, respect_cadence=True)

    assert ticked == [1]
    assert code == 0


def test_a_human_asking_for_a_tick_still_overrules_the_cadence(monkeypatch):
    """`--once` on its own is unchanged: a person typing it means now."""
    code, ticked = _serve_once(monkeypatch, due_in=9.5 * 3600)

    assert ticked == [1], "--once without --if-due must still tick immediately"
    assert code == 0


def test_a_scheduled_if_due_run_is_still_graded_by_the_quota_guard(monkeypatch):
    """`--once` skips the budget guard because a human asking for one tick is
    not a rate. `--once --if-due` IS a rate - six firings a day, forever,
    unattended - and exempting it would leave the one configuration nobody
    watches as the only one the guard never grades.

    Phase 10's lesson, in the module that learned it: a guard that passes the
    case its own documentation warns about is worse than no guard.
    """
    monkeypatch.setattr(
        service, "provider_budget_errors", lambda **_k: ["the_odds_api over its cap"]
    )
    monkeypatch.setattr(service, "serve", lambda *a, **k: 0)

    # 2, not 1: a refusal to start is its own exit code, distinct from a tick
    # that ran and failed. The scheduler can tell them apart; so can a human.
    assert service.main(["run", "--once", "--if-due"]) == 2, "the scheduler is graded"
    assert service.main(["run", "--once"]) == 0, "a human's one tick is not"
