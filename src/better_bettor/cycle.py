"""One Phase A turn: ingest -> predict -> settle, in that order.

    uv run python -m better_bettor.cycle epl
    uv run python -m better_bettor.cycle epl --market totals

Phase A needs 14 days and 200 resolved predictions before `status --advance`
moves anything, and that clock only runs while the loop does. Three separate
commands is three chances to forget one, so this is the single entry point a
scheduler calls. It is deliberately NOT a daemon: an external scheduler that
already handles restarts, logging and machine reboots is a better one than
anything this file would grow into, and Section 23 puts the always-on service
in Phase 6 rather than here.

**A failed step is reported as failed and does not stop the ones after it.**
Those are two separate rules and both matter. Settlement reads results that are
already in the database, so an odds provider being down is no reason to skip it
- yesterday's matches still finished. But a step that failed must never be
summarised as a step that found nothing, which is Section 4's governing rule
applied to the loop: a failure to observe is not an observation of nothing.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.features import MARKETS, MATCH_ODDS
from better_bettor.storage import db


@dataclass(frozen=True)
class StepResult:
    """What one step did, or why it could not.

    `error` is the distinction the whole module exists to preserve: a step with
    `error=None` and a summary of "0 quotes" genuinely observed nothing, while a
    step with an error observed nothing about whether there was anything to
    observe.
    """

    name: str
    summary: str
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _step(name: str, work: Callable[[], str]) -> StepResult:
    """Run one step, converting a crash into a reported failure.

    Broad `except` on purpose, and narrowly scoped: a provider timeout, a schema
    surprise and a bug in our own code all mean the same thing to the loop -
    this step did not happen - and any of them killing the process would take
    settlement down with it. The traceback is kept rather than discarded, so the
    failure is diagnosable instead of merely counted.
    """
    try:
        return StepResult(name, work())
    except Exception as exc:  # noqa: BLE001 - see docstring
        return StepResult(
            name,
            "did not run",
            error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        )


def run(
    league: str,
    *,
    markets: Sequence[str] = (MATCH_ODDS,),
    dry_run: bool = False,
) -> list[StepResult]:
    """One full turn over one league, covering every market named.

    Order matters: ingest before predict so the model sees the freshest board,
    and settle last so a fixture that finished during this turn is resolved in
    it rather than waiting for the next one.

    **Ingest runs once for the league, not once per market**, and that is why
    this takes a list rather than a single market. One board carries every
    market on it, so re-fetching per market buys nothing and costs a multiple
    of the quota: a live six-market EPL turn re-ingested the same board six
    times and exhausted odds-api.io's hourly allowance inside one tick. The
    rate-limit budget in `service` counts one ingest per league per tick, and
    this is what makes that count true.
    """
    from better_bettor import backfill as backfill_module
    from better_bettor import ingest as ingest_module
    from better_bettor import predict as predict_module
    from better_bettor import settle as settle_module

    # Refresh the in-progress season BEFORE settling, because `settle` reads
    # `match_results` and nothing else writes it. Without this the archive
    # stops at the end of the previous season and every prediction the loop
    # makes stays open forever - which is exactly what was happening: 0 of 303
    # predictions had settled, on any league, because the results simply were
    # not there. Phase A's exit was not slow, it was unreachable.
    #
    # Cheap enough to do every tick: football-data is a static CSV per league
    # season, no key and no measured quota, and `store_season` is idempotent.
    season = backfill_module.current_season()
    results = [
        _step(
            "backfill",
            lambda: _describe_backfill(
                backfill_module.backfill(league, [season]), season
            ),
        ),
        _step("ingest", lambda: _describe_ingest(ingest_module.ingest(league, None))),
    ]

    # Tag step names with the market only when there is more than one, so the
    # single-market CLI output is unchanged.
    def name(step: str, market: str) -> str:
        return step if len(markets) == 1 else f"{step}[{market}]"

    with db.connect() as conn:
        for market in markets:
            results.append(
                _step(
                    name("predict", market),
                    lambda m=market: _describe_predict(
                        *predict_module.run(conn, league, market=m, dry_run=dry_run)
                    ),
                )
            )
            results.append(
                _step(
                    name("settle", market),
                    lambda m=market: _describe_settle(
                        settle_module.run(conn, league, market=m)
                    ),
                )
            )
    return results


def _describe_backfill(exit_code: int, season: str) -> str:
    """A season that publishes nothing yet is not a failure.

    Bundesliga's 2026/27 CSV was reachable and empty on 2026-08-26 - the league
    had not started. Reporting that as a failed step would make a healthy tick
    read as broken every week until the season opens.
    """
    if exit_code == 0:
        return f"season {season} refreshed"
    return f"season {season} reported exit {exit_code}"


def _describe_ingest(exit_code: int) -> str:
    # `ingest` reports through an exit code rather than a value. A non-zero one
    # is a failure of the step, so it is raised into the step's error rather
    # than printed as a summary of what the step accomplished.
    if exit_code != 0:
        raise RuntimeError(f"ingest exited {exit_code}")
    return "live board ingested"


def _describe_predict(picks, notes) -> str:
    detail = f"{len(picks)} outcomes logged"
    return f"{detail}; {len(notes)} note(s)" if notes else detail


def _describe_settle(tally) -> str:
    return str(tally)


def render(
    league: str, market: str, results: list[StepResult], *, now: datetime
) -> str:
    lines = [f"Phase A cycle - {league}, {market}  ({now:%Y-%m-%d %H:%M} UTC)", ""]
    for result in results:
        mark = "ok  " if result.ok else "FAIL"
        lines.append(f"  [{mark}] {result.name:<8} {result.summary}")
    failed = [r for r in results if not r.ok]
    if failed:
        lines += ["", "  Failures, in full:"]
        for result in failed:
            lines += ["", f"  --- {result.name} ---", *result.error.splitlines()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="One Phase A cycle.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument(
        "--dry-run", action="store_true", help="predict without writing predictions"
    )
    args = parser.parse_args(argv)

    results = run(args.league, markets=[args.market], dry_run=args.dry_run)
    print(render(args.league, args.market, results, now=datetime.now(UTC)))
    # Non-zero when ANY step failed, so a scheduler notices. A turn where every
    # step ran and found nothing to do is a success, not a failure.
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
