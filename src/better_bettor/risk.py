"""Bankroll safeguards, keyed on whether real money is actually at stake (Section 13).

The distinction this module exists for, and it is easy to get wrong: **the
dividing line is whether a market is ARMED, not which phase it is in.** A market
that has cleared the Section 19 gate and sits in Phase C is still paper-trading
until someone arms it (Section 20). "Passed the gate" and "wagering real money"
are two states, and only the second one turns on the protective stack.

Getting that backwards fails in both directions at once:

  - Gate a circuit breaker on Phase C and a gate-cleared-but-unarmed market
    starts pausing itself on losing streaks - throwing away exactly the training
    signal Section 13 says paper mode must keep.
  - Gate it on "is this real money" inferred from the phase, and an armed
    Phase B market runs with no breakers at all. There is no such market today;
    the code should not be the reason there could be one.

So `Mode` is derived from one boolean and nothing else, and the paper-mode
breakers are not "configured off" - they are structurally absent. A test asserts
that no sequence of paper losses can pause a market, because a config default is
something someone can change by accident and a missing code path is not.

**Paper mode still gets sizing rules and correlated-exposure caps** - those live
in `paper.py` and apply in both modes. They keep the simulated P&L meaningful
rather than protecting anything, so they are not safeguards in this sense.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from better_bettor.paper import Result


class Mode(StrEnum):
    """What is actually at risk. Derived from the arm state, never from phase."""

    PAPER = "paper"
    REAL = "real"


def mode_for(*, armed: bool) -> Mode:
    """One boolean in, one mode out.

    A function rather than an inline conditional at each call site, so the rule
    lives in exactly one place and the docstring above travels with it.
    """
    return Mode.REAL if armed else Mode.PAPER


# --------------------------------------------------------------------------
# Real-money thresholds (Section 13: sensible defaults, every value configurable)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RealMoneyLimits:
    """Defaults, explicitly not tuned answers.

    Section 13 says outright that these are values the user is still building
    intuition for, so they are named, defaulted and overridable rather than
    buried as literals. Each is deliberately stricter than its paper-mode
    counterpart in `paper.py`: real money gets less rope than a simulation, not
    the same amount.
    """

    # Per bet, as a share of bankroll. Half the paper-mode cap.
    max_stake_fraction: float = 0.01
    # Everything currently unsettled, summed, as a share of bankroll.
    max_open_exposure_fraction: float = 0.05
    # Rolling-window loss limits, as a share of bankroll.
    daily_loss_limit_fraction: float = 0.05
    weekly_loss_limit_fraction: float = 0.10
    # The faster-triggering secondary safeguard. A streak can show the model's
    # read has gone stale before the loss limit is anywhere near hit.
    max_consecutive_losses: int = 6


DEFAULT_LIMITS = RealMoneyLimits()


@dataclass(frozen=True)
class Breaker:
    """One safeguard's verdict.

    `tripped` is a tri-state and the third state carries weight:

      True  - the limit is breached, no new real-money bets in this market
      False - measured, and within the limit
      None  - could NOT be measured

    None blocks betting exactly as True does, and for the opposite reason: True
    means the safeguard found a problem, None means the safeguard does not know
    whether there is one. Collapsing None into False lets an unmeasurable
    exposure figure read as a safe one, which is the Section 4 failure applied
    to money instead of to data.
    """

    name: str
    tripped: bool | None
    detail: str

    @property
    def blocks(self) -> bool:
        return self.tripped is not False


@dataclass(frozen=True)
class Exposure:
    """What is currently at stake in one market, and against what bankroll."""

    bankroll: float | None
    open_stake: float
    # (settled_at, profit) for the rolling windows.
    settled: tuple[tuple[datetime, float], ...] = ()
    # Settled results, most recent last. Voids included; the streak logic drops
    # them rather than treating them as either outcome.
    recent_results: tuple[Result, ...] = ()


@dataclass(frozen=True)
class SafeguardStatus:
    """The Section 18 safeguard panel for one market."""

    league_key: str
    market_key: str
    mode: Mode
    breakers: tuple[Breaker, ...]
    # Paper mode shows reset history where real mode shows breaker state: a paper
    # market has no breakers, and an empty panel would read as "all clear"
    # rather than "not applicable".
    bankroll_resets: int = 0

    @property
    def may_bet(self) -> bool:
        return not any(b.blocks for b in self.breakers)

    @property
    def blocked_by(self) -> tuple[Breaker, ...]:
        return tuple(b for b in self.breakers if b.blocks)


def consecutive_losses(results: tuple[Result, ...]) -> int:
    """Length of the current losing streak.

    Voids neither break a streak nor extend it. A postponed match is not the
    model being right, and it is not the model being wrong either - letting a
    void reset the counter would hand a real streak a free pass whenever the
    weather intervened.
    """
    streak = 0
    for result in reversed(results):
        if result is Result.VOID:
            continue
        if result is Result.LOST:
            streak += 1
        else:
            break
    return streak


def losses_within(
    settled: tuple[tuple[datetime, float], ...], *, now: datetime, window: timedelta
) -> float:
    """Net loss inside a rolling window, as a positive number. Zero if net up.

    Net rather than gross: a window holding ten losses and eleven wins has not
    lost anything, and a breaker counting only the losses would pause a market
    that was making money.
    """
    cutoff = now - window
    net = sum(profit for at, profit in settled if at > cutoff)
    return max(-net, 0.0)


def _limit_breaker(name: str, *, value: float, cap: float | None, unit: str) -> Breaker:
    if cap is None:
        return Breaker(name, None, "not measurable: bankroll unknown")
    tripped = value > cap
    verb = "exceeds" if tripped else "within"
    return Breaker(name, tripped, f"{value:,.2f} {unit} {verb} cap {cap:,.2f}")


def assess(
    *,
    league_key: str,
    market_key: str,
    armed: bool,
    exposure: Exposure,
    now: datetime,
    limits: RealMoneyLimits = DEFAULT_LIMITS,
    bankroll_resets: int = 0,
) -> SafeguardStatus:
    """The safeguard state of one market.

    In paper mode this returns an empty breaker tuple, which makes `may_bet`
    True unconditionally. That is not an oversight to be tightened later - it is
    Section 13's requirement stated in code: nothing real is at risk, a losing
    streak is training data, and there is no threshold whose crossing should
    interrupt the learning.
    """
    mode = mode_for(armed=armed)
    if mode is Mode.PAPER:
        return SafeguardStatus(
            league_key=league_key,
            market_key=market_key,
            mode=mode,
            breakers=(),
            bankroll_resets=bankroll_resets,
        )

    bankroll = exposure.bankroll

    def cap(fraction: float) -> float | None:
        return None if bankroll is None else bankroll * fraction

    streak = consecutive_losses(exposure.recent_results)
    breakers = (
        _limit_breaker(
            "open exposure",
            value=exposure.open_stake,
            cap=cap(limits.max_open_exposure_fraction),
            unit="staked",
        ),
        _limit_breaker(
            "daily loss limit",
            value=losses_within(exposure.settled, now=now, window=timedelta(days=1)),
            cap=cap(limits.daily_loss_limit_fraction),
            unit="lost in 24h",
        ),
        _limit_breaker(
            "weekly loss limit",
            value=losses_within(exposure.settled, now=now, window=timedelta(days=7)),
            cap=cap(limits.weekly_loss_limit_fraction),
            unit="lost in 7d",
        ),
        Breaker(
            "consecutive losses",
            streak > limits.max_consecutive_losses,
            f"{streak} in a row, pause at {limits.max_consecutive_losses + 1}",
        ),
    )
    return SafeguardStatus(
        league_key=league_key,
        market_key=market_key,
        mode=mode,
        breakers=breakers,
        bankroll_resets=bankroll_resets,
    )


def real_money_stake_cap(
    *, bankroll: float, limits: RealMoneyLimits = DEFAULT_LIMITS
) -> float:
    """Section 13's per-bet ceiling for an armed market.

    Applied *on top of* `paper.stake_for`'s own cap rather than replacing it, so
    an armed market can only ever stake less than the same market would have
    staked on paper - never more, whichever way the two caps are configured.
    """
    return bankroll * limits.max_stake_fraction


def render(statuses: list[SafeguardStatus]) -> str:
    """Section 18's safeguard panel."""
    if not statuses:
        return "No markets to report on."

    lines: list[str] = []
    for status in statuses:
        lines.append(f"{status.league_key} / {status.market_key}  [{status.mode}]")
        if status.mode is Mode.PAPER:
            lines += [
                (
                    f"  no circuit breakers apply - {status.bankroll_resets} "
                    "bankroll reset(s) on record"
                ),
                "  paper mode optimizes for uninterrupted learning (Section 13)",
            ]
        else:
            for breaker in status.breakers:
                mark = {True: "TRIPPED", False: "ok", None: "UNKNOWN"}[breaker.tripped]
                lines.append(f"  {mark:<8}{breaker.name:<22}{breaker.detail}")
            allowed = "ALLOWED" if status.may_bet else "PAUSED"
            lines.append(f"  new real-money bets: {allowed}")
        lines.append("")
    return "\n".join(lines).rstrip()
