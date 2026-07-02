"""Section 11's autopilot toggle, the always-on loop it starts, and Section 22's
watchdog.

    uv run python -m better_bettor.service status
    uv run python -m better_bettor.service on  --reason "start epl observation"
    uv run python -m better_bettor.service run epl            # the loop
    uv run python -m better_bettor.service run epl --once     # one tick, then exit
    uv run python -m better_bettor.service off --reason "quota work"

**The toggle starts a pipeline; it does not authorise a bet.** Section 11's
toggle runs ingest -> predict -> settle unattended. Real money still needs
Section 20's per-market manual arm step, and there is no code path from this
module to it - not a disabled one, an absent one.

**The watchdog reads two clocks, and keeping them apart is the whole point.**
"Is the process alive" and "is work getting done" are different questions with
different answers, and a service paused by the toggle answers yes to the first
and no to the second. One clock would render that as a dead service, sending
someone to restart a process that is running exactly as instructed - or worse,
render a genuinely dead service as a deliberate pause. So a paused loop still
records a heartbeat tick with outcome `skipped`, and silence means silence:
nothing is running.

Process-level restart is deliberately not implemented here. Section 22 asks for
"a supervisor process or the container runtime's restart policy", and both of
those already exist and are better than anything this file would grow into.
What this file owes them is a loop that does not die of a bad tick, and a health
readout that says when it did.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from dotenv import load_dotenv

from better_bettor.registry import Registry, load_registry
from better_bettor.sources import the_odds_api

# Ticks are recorded in `ingestion_runs` under this provider name. Reusing that
# table rather than adding a service-only one is deliberate: it already carries
# the tri-state outcome (success/failed/skipped) this needs, it is already what
# `last_successful_tick` reads, and a second health table would be a second
# answer to one question.
SERVICE_PROVIDER = "service"

# The cadence the loop is ACTUALLY configured to run at, and the default every
# reader of its health uses. One constant, in the module that also enforces the
# quota guard, because the alternative has now misfired twice.
#
# Phase 10 found `status` hardcoding an hourly staleness bound and condemning a
# 14-hourly loop as DEAD on every check; the fix was a `--interval` flag, and
# CLAUDE.md had to add "pass --interval when you check it" as an instruction a
# human must remember. `dashboard` then shipped without the flag and reported
# `stale after 3.0 h` against a 28-hour loop - the same defect, in the second
# place, found the same way, by reading the output.
#
# A number a human has to remember is a number that gets forgotten, and the run
# where it is forgotten is the run that lies. So the loop's cadence is not a
# flag with an unrelated default: it is this, and `--interval` overrides it for
# one-offs. `run-service.cmd` deliberately passes nothing.
#
# The value is a quota decision, not a freshness preference. the-odds-api
# allows 500 requests per MONTH and bills (regions x markets), so nine leagues
# at h2h+totals costs 18 per tick and 28 hours is the fastest cadence that fits
# (463/month). `provider_budget_errors` refuses anything faster, and a test
# pins this constant against it - so changing the market list or the league
# count without changing this fails the suite rather than the provider.
CONFIGURED_INTERVAL_SECONDS = 100_800

# The bare fallback for a caller that has no loop in mind. Not the loop's
# cadence - see CONFIGURED_INTERVAL_SECONDS for that.
DEFAULT_INTERVAL_SECONDS = 3600

# A missed tick is a blip; three in a row is a pattern. Anything tighter turns
# one slow provider into a false alarm, and false alarms are how a real one gets
# ignored.
STALE_AFTER_TICKS = 3

# How often the loop reports that it is ALIVE, independent of how often it
# WORKS. Phase 6 built the watchdog on two clocks - "is the process alive" and
# "is work getting done" - and they were genuinely distinct while the cadence
# was hourly. At 28 hours they collapsed into one: `serve` slept the entire
# interval in a single call, so nothing at all was written between ticks, the
# liveness bound had no choice but to be three TICKS, and a loop killed the
# moment after a tick read RUNNING for the next 84 hours. The 23-hour silence
# of 2026-08-25 would still be invisible today, on a watchdog built because of
# it.
#
# So the loop wakes at least this often and writes a `skipped` heartbeat when
# it is not due. The tick cadence is untouched and this costs no provider
# quota: nothing is fetched on a heartbeat wake, and `_seconds_until_due`
# counts only `success` rows, so a heartbeat cannot postpone the work it exists
# to prove is still coming.
HEARTBEAT_SECONDS = 3600

# How long to wait before retrying a tick that could not reach the database.
# Short on purpose - see the retry in `serve`.
RETRY_SECONDS = 60

# odds-api.io's free plan, the tightest of the three connected providers (100
# requests/hour, and CLAUDE.md records nine leagues hourly overrunning it).
# Named as a budget rather than buried in a comparison, so raising it is a
# decision someone makes on purpose.
DEFAULT_REQUESTS_PER_HOUR = 100

# Read off the connectors rather than assumed. Cloudbet fetches one competition
# document per league (cloudbet.py `fetch_odds`) and the-odds-api one league
# listing - one request each, whatever the size of the round. odds-api.io
# fetches a listing and then one /odds call per priced event
# (odds_api_io.py:90,102), so its cost scales with the fixture count: a
# ten-match weekend is eleven requests, not one.
#
# This distinction is the guard. Costing every provider at one request per
# league puts nine leagues hourly at 27/hour, comfortably inside the budget -
# and CLAUDE.md records that exact configuration overrunning it. A guard that
# passes the case its own documentation warns about is worse than no guard,
# because it is trusted.
PER_EVENT_PROVIDERS = frozenset({"odds_api_io"})


# One HTTP call is not one unit of quota everywhere, and the-odds-api is where
# that bites: it bills (regions x markets) per call, so asking for one more
# market doubles the cost of a request the guard was counting as one. Adding
# `totals` to the connector on 2026-08-26 did exactly that.
#
# Derived from the connector's own constants rather than restated as a literal.
# A number copied here would be correct on the day it was written and wrong the
# first time someone widened DEFAULT_MARKETS - which is the same shape as every
# rate-limit defect this project has already found: the guard models one thing
# and the provider enforces another. Verified against x-requests-remaining:
# markets="h2h" cost 1, markets="h2h,totals" cost 2.
def _billed_units(spec: str) -> int:
    return len([part for part in spec.split(",") if part.strip()])


CREDITS_PER_CALL: dict[str, int] = {
    "the_odds_api": _billed_units(the_odds_api.DEFAULT_REGIONS)
    * _billed_units(the_odds_api.DEFAULT_MARKETS),
}


# Each provider's own plan, as (requests, window in seconds). Probed, not read
# off a pricing page: the-odds-api reports x-requests-remaining on every
# response and returned 480 of 500 on 2026-08-25.
#
# The windows differ by four orders of magnitude and that is the whole point. A
# single requests/hour budget models odds-api.io's sliding hour and is blind to
# the-odds-api's calendar MONTH - nine leagues four-hourly is 23/hour, inside
# any hourly bar, and 1,620/month against a cap of 500. It would run for three
# days and then go quiet, leaving cloudbet's single book on the board. Below the
# three-book minimum `predict` enforces, so nothing would be predicted, while
# the watchdog reported RUNNING because ticks were still landing.
#
# A provider absent from this table has no cap we have measured. That is not the
# same as having none, and it is deliberately not treated as unlimited-by-proof.
HOUR = 3600
MONTH = 30 * 24 * HOUR
PROVIDER_LIMITS: dict[str, tuple[int, int]] = {
    "odds_api_io": (100, HOUR),
    "the_odds_api": (500, MONTH),
}



# A typical round in a 20-team league. Overridable, because a cup weekend or a
# nine-league sweep is not typical, and the number is a rate estimate rather
# than a measurement of what the next tick will do.
DEFAULT_EVENTS_PER_LEAGUE = 10


class Health(Enum):
    """What the watchdog can tell, including that it cannot tell."""

    NEVER_STARTED = "never started"
    PAUSED = "paused"
    RUNNING = "running"
    FAILING = "failing"
    DEAD = "dead"


@dataclass(frozen=True)
class ServiceHealth:
    state: Health
    enabled: bool
    toggle_set_at: datetime | None
    toggle_reason: str | None
    last_tick_at: datetime | None
    last_tick_outcome: str | None
    last_success_at: datetime | None
    silent_after: timedelta
    stale_after: timedelta
    #: The cadence these bounds were graded against. Carried so the panel can
    #: state it - see `render`.
    interval: timedelta = timedelta(seconds=DEFAULT_INTERVAL_SECONDS)
    #: The revision the RUNNING loop last said it was on, and the one this
    #: checkout is on. A long-lived process loads its code once - see
    #: `_revision`.
    running_revision: str | None = None
    checkout_revision: str | None = None

    @property
    def is_healthy(self) -> bool:
        """PAUSED counts as healthy. A loop doing nothing because it was told to
        is not a fault, and reporting it as one trains the reader to ignore the
        indicator."""
        return self.state in (Health.RUNNING, Health.PAUSED)


REVISION_PREFIX = "rev "


def _revision() -> str | None:
    """The revision this checkout is on, or None if that cannot be established.

    None rather than a guess: an unknown revision and a matching one are
    different facts, and printing the second for the first is what this whole
    line exists to stop.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def health(
    *,
    enabled: bool,
    toggle_set_at: datetime | None,
    toggle_reason: str | None,
    last_tick_at: datetime | None,
    last_tick_outcome: str | None,
    last_success_at: datetime | None,
    now: datetime,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    heartbeat_seconds: int = HEARTBEAT_SECONDS,
    running_revision: str | None = None,
    checkout_revision: str | None = None,
) -> ServiceHealth:
    """Classify the two clocks against the toggle.

    Pure, and taking every input as an argument, because the interesting cases
    are combinations that are a nuisance to reproduce against a live database:
    on-but-dead, off-and-dead, on-and-never-ticked.
    """
    # Two bounds, because there are two clocks and one number cannot grade
    # both. Silence is measured against how often the loop SPEAKS; staleness
    # against how often its work is due to LAND. `min` because a loop ticking
    # faster than it heartbeats already speaks every tick, and a silence bound
    # looser than its own cadence would be slack nothing asked for.
    silent_after = timedelta(
        seconds=min(heartbeat_seconds, interval_seconds) * STALE_AFTER_TICKS
    )
    stale_after = timedelta(seconds=interval_seconds * STALE_AFTER_TICKS)

    def classify() -> Health:
        if last_tick_at is None:
            # Never ticked. Not stale - stale implies it used to run.
            return Health.NEVER_STARTED
        if now - last_tick_at > silent_after:
            # No heartbeat. True whether or not the toggle is on: a stopped
            # process will not resume when someone flips the toggle, and
            # reporting it as PAUSED would promise that it will.
            return Health.DEAD
        if not enabled:
            return Health.PAUSED
        if last_success_at is None or now - last_success_at > stale_after:
            # Alive and ticking, and the work is not landing.
            return Health.FAILING
        return Health.RUNNING

    return ServiceHealth(
        state=classify(),
        enabled=enabled,
        toggle_set_at=toggle_set_at,
        toggle_reason=toggle_reason,
        last_tick_at=last_tick_at,
        last_tick_outcome=last_tick_outcome,
        last_success_at=last_success_at,
        silent_after=silent_after,
        stale_after=stale_after,
        interval=timedelta(seconds=interval_seconds),
        running_revision=running_revision,
        checkout_revision=checkout_revision,
    )


def health_from_db(
    conn,
    *,
    now: datetime | None = None,
    interval_seconds: int = CONFIGURED_INTERVAL_SECONDS,
    heartbeat_seconds: int = HEARTBEAT_SECONDS,
) -> ServiceHealth:
    from better_bettor.storage import db

    state = db.autopilot_state(conn)
    latest = db.last_tick(conn, SERVICE_PROVIDER)
    return health(
        enabled=bool(state[0]) if state else False,
        toggle_set_at=state[1] if state else None,
        toggle_reason=state[2] if state else None,
        last_tick_at=latest[0] if latest else None,
        last_tick_outcome=latest[1] if latest else None,
        last_success_at=db.last_successful_tick(conn, SERVICE_PROVIDER),
        running_revision=db.last_reported_revision(conn, SERVICE_PROVIDER),
        checkout_revision=_revision(),
        now=now or datetime.now(UTC),
        interval_seconds=interval_seconds,
        heartbeat_seconds=heartbeat_seconds,
    )


# ---------------------------------------------------------------------------
# Rate-limit budgeting (Section 22)
# ---------------------------------------------------------------------------


def requests_per_league_tick(
    providers: Iterable[str], *, events_per_league: int = DEFAULT_EVENTS_PER_LEAGUE
) -> int:
    """What one league costs in quota, once, across the given providers.

    Quota, not HTTP calls. The two differ wherever a provider bills per
    (region x market) rather than per request - see CREDITS_PER_CALL - and a
    guard that counted calls would under-charge exactly the provider whose cap
    is tightest.
    """
    return sum(
        (1 + events_per_league if p in PER_EVENT_PROVIDERS else 1)
        * CREDITS_PER_CALL.get(p, 1)
        for p in providers
    )


def requests_per_hour(
    *,
    leagues: int,
    providers: Iterable[str],
    interval_seconds: int,
    events_per_league: int = DEFAULT_EVENTS_PER_LEAGUE,
) -> float:
    """The request rate the loop will generate, per hour.

    An estimate, not a measurement - the fixture count is the part it guesses,
    and `events_per_league` is where that guess lives. `providers` is a list of
    names rather than a count on purpose: they do not cost the same, and the one
    that costs more is the one whose quota is tightest.
    """
    if interval_seconds <= 0:
        raise ValueError("interval must be positive")
    per_tick = leagues * requests_per_league_tick(
        providers, events_per_league=events_per_league
    )
    return per_tick * (3600 / interval_seconds)


class ProviderUsage(NamedTuple):
    """What one provider's own plan costs, over that provider's own window."""

    provider: str
    per_tick: int
    needed: float
    allowed: int
    window: int

    @property
    def over(self) -> bool:
        return self.needed > self.allowed

    @property
    def share(self) -> float:
        return self.needed / self.allowed

    def line(self) -> str:
        return (
            f"{self.provider} {self.needed:.0f} of {self.allowed} per "
            f"{_window_name(self.window)} ({self.share:.0%})"
        )


def provider_usage(
    *,
    leagues: int,
    providers,
    interval_seconds: int,
    events_per_league: int = DEFAULT_EVENTS_PER_LEAGUE,
) -> list[ProviderUsage]:
    """Every provider's plan utilisation, for the refusal AND for the banner.

    One arithmetic with two readers, because they disagreed. `budget_error`
    grades a sliding hour and the startup banner printed only that: on the
    shipped config it reads `1/hour against a budget of 100`, which is 1% of a
    cap that binds nothing, while the-odds-api sits at 469 of the 500 a month
    that actually sets the cadence. The binding constraint was the invisible
    one, and a reader shown 1% concludes there is room for a tenth league.

    Phase 10 taught the GUARD about the monthly window and left the OUTPUT
    speaking only about the hour - the same shape as every other defect in
    CLAUDE.md where a fact was known in one place and not honoured in another.

    A provider absent from PROVIDER_LIMITS is absent here: no cap we have
    measured is not a measurement of no cap. `unmeasured_providers` names
    those, so the banner reports them as unknown rather than omitting them.
    """
    if interval_seconds <= 0:
        raise ValueError("interval must be positive")
    usage = []
    for provider in providers:
        limit = PROVIDER_LIMITS.get(provider)
        if limit is None:
            continue
        allowed, window = limit
        per_tick = leagues * requests_per_league_tick(
            [provider], events_per_league=events_per_league
        )
        usage.append(
            ProviderUsage(
                provider=provider,
                per_tick=per_tick,
                needed=per_tick * (window / interval_seconds),
                allowed=allowed,
                window=window,
            )
        )
    return usage


def unmeasured_providers(providers) -> list[str]:
    """Those with no cap in PROVIDER_LIMITS. Named, never assumed unlimited."""
    return [p for p in providers if p not in PROVIDER_LIMITS]


def provider_budget_errors(
    *,
    leagues: int,
    providers,
    interval_seconds: int,
    events_per_league: int = DEFAULT_EVENTS_PER_LEAGUE,
) -> list[str]:
    """One refusal per provider whose own plan the plan would overrun."""
    errors = []
    for use in provider_usage(
        leagues=leagues,
        providers=providers,
        interval_seconds=interval_seconds,
        events_per_league=events_per_league,
    ):
        if not use.over:
            continue
        per_league = use.per_tick / leagues
        fits = int(use.allowed * interval_seconds / (use.window * per_league))
        errors.append(
            f"refusing to start: {use.provider} allows {use.allowed} "
            f"requests per {_window_name(use.window)} and this plan needs "
            f"{use.needed:.0f}.\n"
            f"  {leagues} league(s) costs {use.per_tick} request(s) per "
            f"tick. Slow to --interval "
            f"{int(interval_seconds * use.needed / use.allowed) + 1}, "
            f"or cut to {max(fits, 0)} league(s)."
        )
    return errors


def _window_name(window: int) -> str:
    return {HOUR: "hour", MONTH: "month"}.get(window, f"{window}s")


def budget_error(
    rate: float,
    budget: int,
    *,
    interval_seconds: int,
    per_tick: float | None = None,
    per_league: float | None = None,
) -> str | None:
    """The refusal message, or None if the plan fits.

    Two bars, and the second exists because the first can be satisfied by
    slowing down while the provider still refuses. A tick fires its requests
    back to back, and odds-api.io's 100/hour is a sliding window, not an
    allowance to average against: nine leagues costs 117 requests in one burst,
    so it trips at request 101 whether the loop runs hourly or daily. Rate alone
    says 29/hour at a 4-hour interval and waves it through - which is this
    module's own warning about a trusted-but-wrong guard, one level up.
    """
    if per_tick is not None and per_tick > budget:
        return (
            f"refusing to start: one tick costs at least {per_tick:.0f} requests "
            f"and the budget is {budget} per hour.\n"
            "  A tick fires them back to back, so a slower --interval does not\n"
            "  help - the provider's window is what refuses, not the average.\n"
            + (
                f"  Cut the league list to at most {int(budget // per_league)} "
                "league(s), or raise --requests-per-hour deliberately."
                if per_league
                else "  Cut the league list, or raise --requests-per-hour "
                "deliberately."
            )
        )
    if rate <= budget:
        return None
    slower = int(3600 * rate / budget)
    return (
        f"refusing to start: at least {rate:.0f} requests/hour, "
        f"budget is {budget}.\n"
        "  That estimate assumes a typical fixture count; a bigger round costs\n"
        "  more. Either raise --requests-per-hour deliberately, cut the league\n"
        "  list, or slow to "
        f"--interval {max(slower, interval_seconds + 1)}."
    )


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TickResult:
    """One league's turn within one tick, across every market it modelled."""

    league_key: str
    markets: tuple[str, ...]
    outcome: str  # success | failed | skipped, matching the schema's CHECK
    detail: str

    @property
    def market_label(self) -> str:
        return ",".join(self.markets) if self.markets else "-"


def modelled_markets(league) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split a league's registry catalog into what has a model and what does not.

    Section 6's catalog is deliberately broader than the model factory: the
    registry lists Cloudbet's native `soccer.asian_handicap/period=ft` and
    friends so ingestion can store them, while `features.MARKETS` holds the two
    the pipeline actually fits. Running a cycle for a market with no
    MarketDefinition raises KeyError, and a live run recorded four of six EPL
    markets as *failed* on exactly that - which reads as a broken pipeline
    rather than as a catalog entry nothing has been built for yet.

    Returned as two tuples rather than one filtered list so the uncovered half
    stays visible. Silently dropping it would make "we do not model this" and
    "this market does not exist" the same output.
    """
    from better_bettor.features import MARKETS

    keys = tuple(m.key for m in league.markets)
    return (
        tuple(k for k in keys if k in MARKETS),
        tuple(k for k in keys if k not in MARKETS),
    )


def tick(
    conn,
    registry: Registry,
    league_keys: list[str],
    *,
    now: datetime | None = None,
) -> list[TickResult]:
    """One turn of the loop across every requested league and market.

    Records what happened before returning it, so a crash in the caller cannot
    lose the evidence that the tick ran.
    """
    from better_bettor.storage import db

    now = now or datetime.now(UTC)
    state = db.autopilot_state(conn)
    enabled = bool(state[0]) if state else False

    if not enabled:
        # The heartbeat. Without this row a paused service and a dead one look
        # the same from outside, which is the failure this module exists to
        # prevent.
        why = "autopilot off" if state else "autopilot has never been turned on"
        db.record_run(
            conn,
            provider=SERVICE_PROVIDER,
            outcome="skipped",
            trigger_reason="scheduled",
            detail=why,
            started_at=now,
        )
        return [TickResult("-", (), "skipped", why)]

    results: list[TickResult] = []
    for league_key in league_keys:
        league = registry.leagues.get(league_key)
        if league is None:
            results.append(TickResult(league_key, (), "failed", "unregistered league"))
            db.record_run(
                conn,
                provider=SERVICE_PROVIDER,
                outcome="failed",
                league_key=league_key,
                trigger_reason="scheduled",
                detail="unregistered league",
                started_at=now,
            )
            continue
        markets, _uncovered = modelled_markets(league)
        if not markets:
            # Skipped, not failed: a league whose whole catalog is unmodelled is
            # a gap in the model factory, not a fault in this tick.
            detail = "no modelled market in this league's catalog"
            results.append(TickResult(league_key, (), "skipped", detail))
            db.record_run(
                conn,
                provider=SERVICE_PROVIDER,
                outcome="skipped",
                league_key=league_key,
                trigger_reason="scheduled",
                detail=detail,
                started_at=now,
            )
            continue
        results.append(_run_league(conn, league_key, markets))
    return results


def _run_league(conn, league_key: str, markets: tuple[str, ...]) -> TickResult:
    """One league's cycle, with its crash converted into a recorded failure.

    One call for every market, because `cycle.run` ingests once per call and a
    call per market would re-fetch the same board once per market - which a live
    run proved is not theoretical: six markets exhausted odds-api.io's hourly
    allowance inside a single tick.

    Broad `except` for the same reason `cycle._step` has one, applied a level
    up: `cycle.run` opens its own connection, so a database outage raises out of
    it rather than becoming a StepResult - and an unattended loop that exits on
    a transient outage is not unattended.
    """
    from better_bettor import cycle
    from better_bettor.storage import db

    started = datetime.now(UTC)
    try:
        steps = cycle.run(league_key, markets=markets)
        failed = [s for s in steps if not s.ok]
        detail = "; ".join(f"{s.name}: {s.summary}" for s in steps)
        if failed:
            detail += " | failed: " + ", ".join(
                f"{s.name} ({s.error.splitlines()[0]})" for s in failed
            )
        outcome = "failed" if failed else "success"
    except Exception as exc:  # noqa: BLE001 - a bad tick must not end the loop
        outcome, detail = "failed", f"{type(exc).__name__}: {exc}"
        traceback.print_exc()

    db.record_run(
        conn,
        provider=SERVICE_PROVIDER,
        outcome=outcome,
        league_key=league_key,
        trigger_reason="scheduled",
        detail=f"{','.join(markets)}: {detail}"[:4000],
        started_at=started,
    )
    return TickResult(league_key, markets, outcome, detail)


def coverage_report(registry: Registry, league_keys: list[str]) -> str:
    """What the loop will and will not cover, printed once at startup.

    Once, not per tick: which markets have models is a fact about the
    configuration, not an event. But it is printed, because a loop quietly
    covering two of a league's six catalogued markets looks identical to one
    covering all six, and the difference only surfaces months later as a market
    with no history.
    """
    lines = ["coverage:"]
    for league_key in league_keys:
        league = registry.leagues.get(league_key)
        if league is None:
            lines.append(f"  {league_key:<18}unregistered - this tick will fail")
            continue
        modelled, uncovered = modelled_markets(league)
        note = f"  {league_key:<18}{len(modelled)}/{len(modelled) + len(uncovered)} "
        note += f"catalogued market(s) modelled: {', '.join(modelled) or 'none'}"
        lines.append(note)
        if uncovered:
            lines.append(f"    {'':<16}no model yet: {', '.join(uncovered)}")
    return "\n".join(lines)


class _Stopper:
    """SIGINT/SIGTERM set a flag rather than killing the process mid-tick.

    A container stop that lands between `record_run` and the next sleep leaves
    the log complete; one that lands inside a cycle would leave the tick
    unrecorded, and an unrecorded tick reads as a service that stopped for an
    unknown reason.
    """

    def __init__(self) -> None:
        self.stopping = False
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._handle)
            except ValueError:  # not on the main thread
                pass

    def _handle(self, *_: object) -> None:
        print("\nstop requested - finishing this tick", flush=True)
        self.stopping = True


def _seconds_until_due(
    conn, interval_seconds: int, *, now: datetime | None = None
) -> float:
    """How much of the cadence is left, measured from the last tick that landed.

    `serve` ticks as its first act. That is right after an outage and wrong
    after a restart, and a restart is the normal case here: the supervisor
    starts this loop at every logon, so on a machine that is switched off
    overnight the effective cadence is "once per logon" and not the interval
    at all. The quota guard budgets `requests_per_tick * month / interval` and
    refuses anything faster - and a restart walks straight past it, unmeasured,
    because the guard reasons about an interval nothing enforces.

    That is Phase 10's third defect from the other side. There the loop passed
    an hourly bar and overran a monthly cap; here it passes the monthly bar and
    overruns it anyway, because the divisor was never true.

    Measured on this machine before the fix: **eleven `serve` starts in two
    days** (the log's own `loop:` banners), the-odds-api quota 470 -> 319.
    The budget for two days at a 28-hour cadence is about 31.

    Reads the same row the watchdog does, and only `success` rows count - the
    skipped heartbeat this gate itself writes must not postpone the next tick.
    No last tick at all means the loop has never run, which is a reason to tick
    now rather than to wait.
    """
    from better_bettor.storage import db

    last = db.last_successful_tick(conn, SERVICE_PROVIDER)
    if last is None:
        return 0.0
    elapsed = ((now or datetime.now(UTC)) - last).total_seconds()
    # Clamped both ways: a clock that jumped backwards, or a row stamped in the
    # future, must not park the loop for longer than one interval.
    return max(0.0, min(float(interval_seconds), interval_seconds - elapsed))


def serve(
    league_keys: list[str],
    *,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    heartbeat_seconds: int = HEARTBEAT_SECONDS,
    once: bool = False,
    respect_cadence: bool = False,
    registry: Registry | None = None,
    sleep=time.sleep,
) -> int:
    from better_bettor.storage import db

    registry = registry or load_registry()
    # Read once, at startup, because that is the moment it becomes true: this
    # process will run this code until it is restarted.
    revision = _revision() or "unknown"
    print(f"loop starting on {REVISION_PREFIX}{revision}", flush=True)
    print(coverage_report(registry, league_keys), flush=True)
    stopper = _Stopper()
    while True:
        stamp = f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S}"
        due_in = 0.0
        try:
            with db.connect() as conn:
                # `--once` is a human asking for a tick on purpose, so it never
                # waits. The gate exists to stop restarts spending quota the
                # cadence never budgeted, not to overrule an explicit request.
                #
                # `respect_cadence` is the third caller: a SCHEDULER, which is
                # neither. cron cannot express 28 hours - the closest it has is
                # daily, and daily is 540 the-odds-api credits a month against
                # a cap of 500, which is the exact overrun this cadence was
                # chosen to avoid. So an external schedule fires OFTEN and asks
                # the loop whether a tick is due, leaving the cadence where it
                # already lives instead of restating it in a crontab that
                # cannot hold it.
                if once and respect_cadence:
                    due_in = _seconds_until_due(conn, interval_seconds)
                else:
                    due_in = 0.0 if once else _seconds_until_due(conn, interval_seconds)
                if due_in > 0:
                    # The heartbeat, for the reason the autopilot pause writes
                    # one: a loop deliberately waiting out its cadence and a
                    # dead loop look identical from outside without it.
                    db.record_run(
                        conn,
                        provider=SERVICE_PROVIDER,
                        outcome="skipped",
                        trigger_reason="scheduled",
                        # The heartbeat is the only row a LONG-LIVED process
                        # writes often, which makes it the only place that can
                        # say which code that process is running. A Python
                        # process loads its modules once: every fix committed
                        # after it started is not in it, and nothing said so.
                        detail=(
                            f"{REVISION_PREFIX}{revision} | "
                            f"within cadence, next tick due in {due_in / 3600:.1f} h"
                        ),
                    )
                results = [] if due_in > 0 else tick(conn, registry, league_keys)
        except Exception as exc:  # noqa: BLE001 - any failure to reach the DB
            # An unreachable database is the one failure a restart guarantees:
            # the supervisor starts this loop at logon and the container runtime
            # takes longer than that to come up. `tick` is already resilient per
            # league - but that resilience lives INSIDE a connection the loop
            # could not open, so a loop advertised as surviving 500 bad ticks
            # died on the first one after every reboot. It cannot even record
            # the fact: the heartbeat is a row in the database that is down, so
            # the watchdog correctly reads DEAD while this retries.
            print(f"[{stamp}] failed   no tick: {exc!r}", flush=True)
            if once:
                return 1
            # Retried fast rather than at the full interval, because the cause
            # is usually a container that is seconds away from being ready and
            # the alternative is sleeping 14 hours through a 30-second outage.
            # It costs no provider quota: nothing was fetched.
            sleep(min(RETRY_SECONDS, interval_seconds))
            if stopper.stopping:
                return 0
            continue
        if due_in > 0:
            print(
                f"[{stamp}] skipped  no tick: within cadence, "
                f"next due in {due_in / 3600:.1f} h",
                flush=True,
            )
            if once:
                # Not a failure. A scheduler firing more often than the cadence
                # is the design, and a non-zero exit here would paint every
                # such run red until nobody reads the red.
                return 0
            # Bounded, so the loop speaks more often than it works. Sleeping
            # the whole remainder in one call is what collapsed the two clocks
            # into one - see HEARTBEAT_SECONDS.
            sleep(min(due_in, heartbeat_seconds))
            if stopper.stopping:
                return 0
            continue
        for result in results:
            print(
                f"[{stamp}] {result.outcome:<8}"
                f"{result.league_key}/{result.market_label}  {result.detail}",
                flush=True,
            )
        if once or stopper.stopping:
            return 0
        sleep(min(interval_seconds, heartbeat_seconds))
        if stopper.stopping:
            return 0


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _ago(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    minutes = (now - then).total_seconds() / 60
    if minutes < 90:
        return f"{minutes:.0f} min ago"
    return f"{minutes / 60:.1f} h ago"


ADVICE = {
    Health.NEVER_STARTED: (
        "No tick has ever been recorded. Start the loop with `service run <league>`."
    ),
    Health.PAUSED: (
        "Deliberately idle. The loop is alive and the toggle is off - not a fault."
    ),
    Health.RUNNING: "Ticking, and the ticks are succeeding.",
    Health.FAILING: (
        "The loop is alive and its work is not landing. Read the last tick's "
        "detail before restarting anything."
    ),
    Health.DEAD: (
        "No heartbeat. Whatever runs the loop is not running it - flipping the "
        "toggle will not bring it back."
    ),
}


def _revision_line(h: ServiceHealth) -> str:
    """What the loop is running, against what this checkout holds.

    A long-lived process loads its modules once. Every fix committed after it
    started is in the repository and not in the loop, and the difference is
    invisible from every other line on this panel: the state still reads
    RUNNING, the ticks still land, and they land through last week's bug. This
    project has 129 commits of fixes waiting on a remote and no way, until
    this line, to ask which of them the running loop actually has.

    Unknown is printed as unknown. A revision the loop never stamped is not
    evidence that it matches.
    """
    running, checkout = h.running_revision, h.checkout_revision
    if running is None:
        return (
            "the running loop has not said which revision it is on"
            + (f" (this checkout is {checkout})" if checkout else "")
        )
    if checkout is None:
        return f"loop on {running}; this checkout's revision could not be read"
    if running == checkout:
        return f"{running}, matching this checkout"
    return f"loop on {running}, checkout on {checkout} - RESTART to pick up the difference"


def render(h: ServiceHealth, *, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    toggle = "ON" if h.enabled else "OFF"
    if h.toggle_set_at is None:
        toggle += " (never set)"
    lines = [
        "AUTOPILOT / SERVICE HEALTH (Sections 11, 22)",
        "",
        f"  state            {h.state.value.upper()}",
        f"  autopilot        {toggle}",
    ]
    if h.toggle_set_at is not None:
        lines.append(
            f"                   set {_ago(h.toggle_set_at, now)} - {h.toggle_reason}"
        )
    lines += [
        # The two clocks, printed as two lines, for the reason in the module
        # docstring. Their labels say which question each one answers.
        f"  process alive    last tick {_ago(h.last_tick_at, now)}"
        + (f" ({h.last_tick_outcome})" if h.last_tick_outcome else ""),
        f"  work landing     last success {_ago(h.last_success_at, now)}",
        # Stated, because the line above it is a quotation. `toggle_reason` is
        # what a human wrote when they flipped the switch and the audit trail
        # keeps it verbatim - so on this machine it still reads "at 14h", the
        # cadence before totals doubled the per-league cost. Rewriting it would
        # falsify the record; printing the configured number beside it is what
        # stops the record being read as the configuration. It is the single
        # most consequential operating parameter here and it appeared nowhere a
        # human looks, only implicitly inside the two staleness bounds.
        f"  cadence          {h.interval.total_seconds() / 3600:.1f} h between ticks",
        (
            f"  silent after     {h.silent_after.total_seconds() / 3600:.1f} h"
            "  (nothing said at all -> DEAD)"
        ),
        (
            f"  stale after      {h.stale_after.total_seconds() / 3600:.1f} h"
            "  (speaking, nothing landing -> FAILING)"
        ),
        f"  code             {_revision_line(h)}",
        "",
        f"  {ADVICE[h.state]}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="Autopilot toggle and the always-on loop."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (("on", "turn autopilot on"), ("off", "turn autopilot off")):
        flip = sub.add_parser(name, help=help_text)
        # Required, not defaulted. A toggle flip with no stated reason is not
        # auditable, which is the rule market_phase already follows.
        flip.add_argument("--reason", required=True, help="why - recorded in the log")

    # The staleness bound is three ticks, so it only means anything if it
    # knows the cadence the loop actually runs at. Left at the default, a
    # healthy 4-hourly loop reads DEAD every time - and an indicator that
    # cries wolf is an indicator nobody reads.
    status = sub.add_parser("status", help="the watchdog readout")
    status.add_argument(
        "--interval",
        type=int,
        default=CONFIGURED_INTERVAL_SECONDS,
        help="the loop's tick interval in seconds - must match `run --interval`",
    )

    run = sub.add_parser("run", help="run the loop")
    run.add_argument("leagues", nargs="*", help="default: every registered league")
    run.add_argument("--interval", type=int, default=CONFIGURED_INTERVAL_SECONDS)
    run.add_argument("--once", action="store_true", help="one tick, then exit")
    run.add_argument(
        "--if-due",
        action="store_true",
        help="with --once: tick only if the cadence says one is due, else exit 0",
    )
    run.add_argument("--requests-per-hour", type=int, default=DEFAULT_REQUESTS_PER_HOUR)

    args = parser.parse_args(argv)
    from better_bettor.storage import db

    if args.command in ("on", "off"):
        with db.connect() as conn:
            db.set_autopilot(conn, enabled=args.command == "on", reason=args.reason)
        print(f"autopilot {args.command} - {args.reason}")
        if args.command == "on":
            print("This starts the pipeline. It does not arm real money:")
            print("Section 20's per-market arm step is separate, and untaken.")
        return 0

    if args.command == "status":
        with db.connect() as conn:
            status = health_from_db(conn, interval_seconds=args.interval)
        print(render(status))
        # Non-zero when the watchdog says unhealthy, so a supervisor, a task
        # scheduler or a shell `||` can read it. `is_healthy` was written with
        # exactly this tri-state - PAUSED counts as healthy, because reporting
        # deliberate idleness as a fault trains a reader to ignore the
        # indicator - and had no caller: the readout always exited 0, so the
        # one component whose job is to be checkable could not be checked by
        # anything but a human reading it.
        return 0 if status.is_healthy else 1

    registry = load_registry()
    leagues = args.leagues or list(registry.leagues)
    per_league = requests_per_league_tick(registry.odds_providers)
    rate = requests_per_hour(
        leagues=len(leagues),
        providers=registry.odds_providers,
        interval_seconds=args.interval,
    )
    error = budget_error(
        rate,
        args.requests_per_hour,
        interval_seconds=args.interval,
        per_tick=len(leagues) * per_league,
        per_league=per_league,
    )
    # `--once` alone is a single tick a human asked for, not a rate. The guard
    # is about a loop left running, so it does not block one deliberate turn.
    # Two guards, two failure modes. The one above protects a sliding hour; this
    # one protects each provider's own plan, whose window may be a month.
    plan_errors = provider_budget_errors(
        leagues=len(leagues),
        providers=registry.odds_providers,
        interval_seconds=args.interval,
    )
    # `--if-due` is the exception, and it is the case that matters most.
    # A scheduler firing `--once --if-due` six times a day forever IS a rate -
    # it is the unattended deployment - and exempting it would leave the one
    # configuration nobody watches as the only one the quota guard never
    # grades. That is Phase 10's lesson exactly: a guard that passes the case
    # its own documentation warns about is worse than no guard, because it is
    # trusted.
    a_human_asked_for_one = args.once and not args.if_due
    if not a_human_asked_for_one and (error or plan_errors):
        for message in ([error] if error else []) + plan_errors:
            print(message)
        return 2
    print(
        f"loop: {len(leagues)} league(s), every {args.interval}s, "
        f">= {len(leagues) * per_league} requests per tick and {rate:.0f}/hour "
        f"against a budget of {args.requests_per_hour}"
    )
    # ...and, beside it, each provider's OWN plan. The line above grades a
    # sliding hour, which on this config reads 1 of 100 - 1% of a cap that
    # binds nothing - while the-odds-api's calendar month is what actually
    # sets the 28-hour cadence. Printing only the slack one invites the tenth
    # league that the guard would then refuse.
    for use in provider_usage(
        leagues=len(leagues),
        providers=registry.odds_providers,
        interval_seconds=args.interval,
    ):
        print(f"  quota: {use.line()}")
    for provider in unmeasured_providers(registry.odds_providers):
        print(f"  quota: {provider} no cap measured - not a measurement of none")
    return serve(
        leagues,
        interval_seconds=args.interval,
        once=args.once,
        respect_cadence=args.if_due,
        registry=registry,
    )


if __name__ == "__main__":
    sys.exit(main())
