"""Where each market stands, and whether it has earned the next phase (Section 11).

    uv run python -m better_bettor.status epl
    uv run python -m better_bettor.status epl --advance

Read-only by default. `--advance` lets a market move A -> B when it has cleared
the Phase A bars, and records why. That transition is paper-to-paper, so it is
safe to automate; the one transition that is never automatic is the Section 2
arm step into real money, which does not live in this file and will not.

The numbers are deliberately kept apart rather than blended into a single
score. Section 18 asks for exactly this separation: raw hit rate flatters a
model that backs favourites, unit ROI is what pays, and calibration is what
says the probabilities mean anything. A market can look good on one and bad on
the others, and that pattern is the diagnosis.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.features import MARKETS, MATCH_ODDS
from better_bettor.paper import (
    DEFAULT_PHASE_CRITERIA,
    Phase,
    PhaseAssessment,
    Result,
    assess_phase_a,
    calibration_error,
    phase_a_progress,
    staked_wagers,
)
from better_bettor.storage import db


@dataclass(frozen=True)
class MarketStatus:
    league_key: str
    market_key: str
    phase: Phase
    entered_at: datetime
    settled: int
    staked_bets: int
    hit_rate: float | None
    roi: float | None
    calibration_error: float | None
    #: The same statistic on the LAST observation of each outcome. Phase A is
    #: not graded on it; the gap says how much the model moved mid-sample.
    calibration_error_latest: float | None
    bankroll: float | None
    assessment: PhaseAssessment
    progress: float


def first_observation_per_outcome(rows: list[dict]) -> list[dict]:
    """One row per outcome - the FIRST time it was predicted, not every time.

    `predict` logs an outcome again whenever its price moves, deliberately: a
    moved line is new information and the observation log should carry it. The
    idempotency key therefore includes the price, so the row count is not the
    observation count, and the gap between them is a function of how often the
    loop ticks and how volatile the fixture was.

    That matters because Phase A exits on 200 RESOLVED predictions and is graded
    on calibration, and counting rows makes both of those depend on cadence.
    A fixture inside `predict`'s 72h window at a 14-hour interval gets about
    five looks, so a market could clear a 200 bar on ~40 real outcomes; the same
    board at 28 hours would take twice as long having observed exactly as much.
    Calibration is worse still - weighting each outcome by how many times its
    line moved builds the curve preferentially out of volatile fixtures.

    **The earliest observation, not the newest.** Both are defensible and this
    one is the conservative reading: it is the prediction the system would have
    acted on, whereas the newest sits closest to kickoff with the best-informed
    consensus behind it and would flatter the calibration that Phase A's exit is
    graded on. `dashboard` picks the newest for live recommendations, which is a
    different question - which price is still available to take.

    ROI deliberately does NOT use this. Every staked row is a real bet, and two
    stakes on one outcome at two prices are two bets, not one observed twice.

    The market is part of an outcome's identity even though every caller so far
    passes one market's rows. Left out, a caller that pools markets - and
    `dashboard`'s calibration curve is one - would collapse `h2h` and `totals`
    predictions on the same fixture wherever they share an outcome name, and
    the collapse would look exactly like correct deduplication.
    """
    seen: dict[tuple[str, str, str], dict] = {}
    for row in rows:  # settled_predictions returns oldest first
        # Subscript, not `.get`. A caller that omits the column would otherwise
        # key every row on None and collapse the markets this paragraph exists
        # to keep apart - silently, and looking exactly like correct
        # deduplication, which is the one failure with no reader. Every source
        # selects `p.market_key`; a future one that does not should raise here
        # rather than return a plausible number.
        key = (row["event_key"], row["market_key"], row["outcome_name"])
        seen.setdefault(key, row)
    return list(seen.values())


def last_observation_per_outcome(rows: list[dict]) -> list[dict]:
    """One row per outcome - the LAST time it was predicted.

    Reported ALONGSIDE the first, never instead of it. Phase A is graded on the
    first, for the reason above; the gap between the two calibration numbers is
    a measurement in its own right, and it is the one this project needs most:
    **it says how much the model changed while the sample was being collected.**

    That is not hypothetical here. Coventry City's Draw went 0.639 -> 0.267 on
    one fixture the moment the current-season backfill gave a promoted club its
    history, against a market that moved 0.003 - and Phase A will grade the
    0.639. Across the live ledger, 7.2% of consecutive observation pairs moved
    the model by 5+ probability points while the market's median move on those
    same pairs was 0.23 of a point.

    **The gap measures movement, not improvement, and the live board says so.**
    On epl/h2h's first six settled outcomes it reads 0.0351 against 0.1037 -
    the re-observed number is WORSE. At six outcomes both are noise, which is
    the point of printing them side by side rather than printing whichever is
    kinder: a difference that large on a sample that small is a statement about
    the sample.

    Grading on the first stays right - it is the prediction the system would
    have acted on. What a reader gains is the ability to tell "this model
    cannot calibrate" from "this model moved a lot while the ledger was being
    filled", and only the second of those is fixed by waiting.
    """
    seen: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        # Subscript for the reason `first_observation_per_outcome` gives.
        seen[(row["event_key"], row["market_key"], row["outcome_name"])] = row
    return list(seen.values())


def summarize(
    rows: list[dict],
    *,
    league_key: str,
    market_key: str,
    phase: Phase,
    entered_at: datetime,
    bankroll: float | None,
    now: datetime | None = None,
) -> MarketStatus:
    """Turn the settled log into the numbers Section 18 wants separated.

    `hit_rate` counts only decided predictions, and `roi` only the ones that
    carried a stake. Those are different denominators on purpose: a Phase A
    market has a hit rate and no ROI at all, and reporting 0% return for it
    would be a fabricated number rather than an absent one.
    """
    now = now or datetime.now(UTC)
    observed = first_observation_per_outcome(rows)
    decided = [row for row in observed if row["result"] != Result.VOID.value]
    # `paper.staked_wagers`, not a fourth copy of the filter. A void returns
    # the stake, so counting it here put a different ROI on this screen from
    # the one the Section 19 gate promotes on.
    staked = staked_wagers(rows)

    hit_rate = (
        sum(1 for row in decided if row["result"] == Result.WON.value) / len(decided)
        if decided
        else None
    )
    total_staked = sum(float(row["stake"]) for row in staked)
    roi = (
        (sum(float(row["returned"]) for row in staked) - total_staked) / total_staked
        if total_staked > 0
        else None
    )
    error = calibration_error(
        [
            (float(row["predicted_probability"]), Result(row["result"]))
            for row in observed
        ]
    )
    latest_error = calibration_error(
        [
            (float(row["predicted_probability"]), Result(row["result"]))
            for row in last_observation_per_outcome(rows)
        ]
    )

    return MarketStatus(
        league_key=league_key,
        market_key=market_key,
        phase=phase,
        entered_at=entered_at,
        settled=len(observed),
        staked_bets=len(staked),
        hit_rate=hit_rate,
        roi=roi,
        calibration_error=error,
        calibration_error_latest=latest_error,
        bankroll=bankroll,
        assessment=assess_phase_a(
            started_at=entered_at,
            now=now,
            resolved=len(observed),
            calibration_error=error,
        ),
        progress=phase_a_progress(
            started_at=entered_at, now=now, resolved=len(observed)
        ),
    )


def status_for(conn, league_key: str, market_key: str, *, now: datetime | None = None):
    """One market's status, or None if it has never been observed.

    None rather than a default Phase A row: a market nothing has ever predicted
    on is not "in observation", it is not started, and a dashboard that showed
    it as observing would be reporting progress that is not happening.
    """
    current = db.current_phase(conn, league_key, market_key)
    if current is None:
        return None
    phase, entered_at, _reason = current
    return summarize(
        db.settled_predictions(conn, league_key, market_key),
        league_key=league_key,
        market_key=market_key,
        phase=Phase(phase),
        entered_at=entered_at,
        bankroll=db.current_bankroll(conn, league_key, market_key),
        now=now,
    )


def advance(conn, status: MarketStatus) -> str | None:
    """Move a market from A to B when it has cleared the bars. Returns the
    reason recorded, or None if nothing changed.

    Only A -> B. B -> C is the Section 19 promotion gate, which is graded on
    CLV and a confidence interval excluding zero rather than on the Phase A
    bars, and it is not this function's decision to make.
    """
    if status.phase is not Phase.OBSERVE or not status.assessment.ready:
        return None
    db.record_phase(
        conn,
        league_key=status.league_key,
        market_key=status.market_key,
        phase=Phase.PAPER.value,
        reason=status.assessment.reason,
    )
    conn.commit()
    return status.assessment.reason


def _measured(value: float | None, template: str, absent: str) -> str:
    """A number that could not be computed prints as a reason, never as zero.
    Section 4's distinction, applied to the dashboard."""
    return absent if value is None else template.format(value)


def render(status: MarketStatus | None, *, league_key: str, market_key: str) -> str:
    if status is None:
        return (
            f"{league_key} / {market_key}: not started - no prediction has ever "
            "been logged for this market, which is not the same as Phase A"
        )

    criteria = DEFAULT_PHASE_CRITERIA
    lines = [
        f"{status.league_key} / {status.market_key}",
        "",
        f"  phase            {status.phase.value}  since {status.entered_at:%Y-%m-%d %H:%M}",
        f"  Phase A progress {status.progress:.0%}"
        + f"  (needs {criteria.min_days}d and {criteria.min_resolved} resolved)",
        f"  settled          {status.settled}  ({status.staked_bets} carried a stake)",
        "",
        _measured(status.hit_rate, "  hit rate         {:.1%}",
                  "  hit rate         not measurable - nothing has settled"),
        _measured(status.calibration_error, "  calibration      {:.4f}",
                  "  calibration      not measurable - too few resolved predictions"),
        # Phase A grades the first observation of each outcome. Printing the
        # last one beside it is not a second opinion on the same number - it is
        # how much the model moved while the sample was being collected, which
        # is the difference between "this model cannot calibrate" and "this
        # model has since been repaired and the ledger still holds the old
        # prediction". Omitted when the two agree, which needs no line.
        *(
            []
            if status.calibration_error is None
            or status.calibration_error_latest is None
            or abs(status.calibration_error_latest - status.calibration_error) < 5e-5
            else [
                (
                    f"  ...re-observed   {status.calibration_error_latest:.4f}"
                    "  (the last observation of each outcome, NOT what Phase A"
                    " grades - the gap is how much the model moved mid-sample)"
                )
            ]
        ),
        _measured(status.roi, "  unit ROI         {:+.2%}",
                  "  unit ROI         none - no prediction carried a stake"),
        _measured(status.bankroll, "  bankroll         {:.2f}",
                  "  bankroll         not opened"),
        "",
        f"  {status.assessment.reason}",
    ]
    if status.hit_rate is not None and status.roi is None:
        lines.append(
            "  A hit rate without a return is exactly what Phase A should show: "
            "predictions are being scored, no money is being risked."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Per-market lifecycle status.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument(
        "--advance", action="store_true",
        help="promote A -> B if the Phase A bars are cleared (never into real money)",
    )
    args = parser.parse_args(argv)

    with db.connect() as conn:
        status = status_for(conn, args.league, args.market)
        print(render(status, league_key=args.league, market_key=args.market))
        if args.advance and status is not None and (reason := advance(conn, status)):
            print(f"\npromoted to Phase B: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
