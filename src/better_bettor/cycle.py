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
import re
import sys
import traceback
from collections import Counter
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
    # The results archive feeds models and settlement. A league with no
    # modelled market (NBA: accumulating its own odds history, Route 2) has
    # neither, and football-data does not carry it - so its turn is the board.
    results = []
    if markets:
        results.append(
            _step(
                "backfill",
                lambda: backfill_module.backfill(
                    league, [season], trigger_reason="scheduled"
                ).describe(),
            )
        )
    results.append(
        _step("ingest", lambda: _describe_ingest(ingest_module.ingest(league, None)))
    )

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
                        *predict_module.run(conn, league, market=m, dry_run=dry_run),
                        written=not dry_run,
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


def _describe_ingest(exit_code: int) -> str:
    # `ingest` reports through an exit code rather than a value. A non-zero one
    # is a failure of the step, so it is raised into the step's error rather
    # than printed as a summary of what the step accomplished.
    if exit_code != 0:
        raise RuntimeError(f"ingest exited {exit_code}")
    return "live board ingested"


# How many distinct note KINDS to name in the tick line. Three is enough to
# separate "the board is thin today" from "one thing is wrong with every
# fixture", and few enough that the line stays readable in a log.
_NOTE_KINDS_SHOWN = 3


def _note_kind(note: str) -> str:
    """A note stripped to its shape, so notes about different fixtures group.

    Notes are `"<event_key>: <what happened>"` with the counts inline, so the
    text is unique per fixture and un-summarisable as it stands. Dropping the
    key and blanking the digits leaves the KIND: "only N book(s) price the full
    market" is one thing that happened ten times, not ten things.

    Deliberately a text normalisation rather than a category enum on the note
    itself. `predict` builds these strings at a dozen call sites and an enum
    would have to be threaded through all of them plus their tests; this
    degrades gracefully for a note shape nobody anticipated, which is the shape
    that will matter.

    Only free-standing numbers are blanked. Blanking every digit turns `h2h`
    into `hNh` and `period=1h` into `period=Nh`, which is a market name a
    reader then cannot look up - the summary has to stay greppable against the
    thing it is summarising.
    """
    _, _, what = note.partition(": ")
    text = what or note
    return re.sub(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])", "N", text)


def _describe_predict(picks, notes, *, written: bool = True) -> str:
    """The tick line, and why it names the notes rather than counting them.

    `"36 outcomes logged; 40 note(s)"` is what this printed while the-odds-api's
    twenty books were failing to translate on 61% of fixtures, three leagues
    were logging zero h2h outcomes, and the reason was sitting in those notes in
    plain English. A bare count cannot distinguish a quiet Tuesday from a
    pipeline that has stopped working, and both look like a successful tick.
    """
    # "logged" is a claim about the ledger, and a dry run makes none. The line
    # said "36 outcomes logged" directly above a note reading "nothing
    # written" - two answers to one question on one line, which is the defect
    # the dashboard's own docstring already forbids one layer up.
    detail = f"{len(picks)} outcomes {'logged' if written else 'computed, none logged'}"
    if not notes:
        return detail

    kinds = Counter(_note_kind(note) for note in notes)
    named = ", ".join(
        f"{count}x {kind}" for kind, count in kinds.most_common(_NOTE_KINDS_SHOWN)
    )
    rest = len(kinds) - min(len(kinds), _NOTE_KINDS_SHOWN)
    if rest:
        named += f", and {rest} other kind(s)"
    return f"{detail}; {len(notes)} note(s): {named}"


def _describe_settle(tally) -> str:
    """The settlement step's line in the service log.

    It was `str(tally)` - a raw dict repr, in the log a human reads to find out
    what the loop did. Every count carried equal weight there, so `pending: 35`
    and `overdue: 12` looked the same, and the second is the one that needs a
    person. Same fix as `_describe_predict` directly above, which stopped
    printing `N note(s)` for the same reason: a count is not a summary.
    """
    settled = int(tally["won"]) + int(tally["lost"]) + int(tally["void"])
    head = f"{settled} settled"
    if settled:
        head += f" (won {tally['won']}, lost {tally['lost']}, void {tally['void']})"
    parts = [head]
    if tally.get("pending"):
        parts.append(f"{tally['pending']} pending")
    # Named separately and last, so it is the thing the eye lands on. A void is
    # never inferred from this - see `settle.OVERDUE_DAYS` - but a prediction
    # this old is the case the void state exists for, and until 2026-08-28
    # nothing in this system could reach that state at all.
    if tally.get("overdue"):
        parts.append(f"{tally['overdue']} OVERDUE (>7d, no result)")
    if tally.get("resets"):
        parts.append("bankroll topped up")
    if settled:
        parts.append(f"{tally['profit']:+.2f} units")
    return ", ".join(parts)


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
