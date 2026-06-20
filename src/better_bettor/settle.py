"""Settle logged predictions against results (Sections 12, 13).

    uv run python -m better_bettor.settle epl

A settlement is a new fact about the world, so it is appended rather than
folded back into the prediction it settles — the prediction row says what was
believed and at what price, and that must stay true afterwards (Section 22).

Three states, not two. A void returns the stake and counts as neither a win nor
a loss; a run of voids scored as pushes at evens would quietly flatter the win
rate. A match with no published result is neither settled nor void: it is still
open, and staying open is the honest answer while the archive has not published
(Section 4).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.features import MARKETS, MATCH_ODDS, MarketDefinition
from better_bettor.paper import DEFAULT_BANKROLL, needs_reset, profit_of
from better_bettor.paper import settle as settle_one
from better_bettor.storage import db

# Section 12: a fixture in one of these states is not going to produce a score,
# so a bet on it returns the stake. Anything else is still pending.
VOID_STATUSES = frozenset({"postponed", "abandoned", "cancelled"})

# How long past kickoff a prediction may sit unresulted before it is worth a
# human's attention.
#
# NOT a void threshold, and deliberately not one. A void is a positive
# statement that the match will not settle and must come from the fixture's
# status; inferring it from an absence is what this module's docstring
# forbids. This only separates "the publisher is behind" from "something is
# wrong", which the tally could not do at all - both were `pending`.
#
# Seven days, against a publication lag measured at 2-3 days on football-data
# (fixtures played 2026-08-25 and 08-26 were unpublished on 08-27, and the
# pattern suggests batch updates rather than a fixed delay). Far enough past
# the observed lag that a row reaching it is not simply slow.
OVERDUE_DAYS = 7


def outcome_won(
    definition: MarketDefinition,
    outcome_name: str,
    home_goals: int,
    away_goals: int,
    point: float | None = None,
) -> bool:
    """Did this selection win, given the score?

    Routed through the market definition's own label rule rather than a second
    copy of the scoring logic here. One rule per market, in one place: a totals
    line that changed would otherwise have to be remembered in two files, and
    the one that was forgotten would settle bets wrong without ever failing.

    A market whose line is per fixture cannot be settled without that line, and
    an unlabelable line (a handicap that pushed or split the stake) cannot be
    settled into a won/lost pair at all. Both raise. The alternative is what
    this signature used to do by accident once `label_for` gained a None: every
    handicap bet would compare against None, miss, and settle as a LOSS - money
    paid out wrongly, with no error anywhere to notice it.
    """
    if definition.line_is_per_fixture and point is None:
        raise ValueError(
            f"{definition.key} settles against a per-fixture line and none was "
            "given - refusing to settle rather than assume one"
        )
    label = definition.label_for(int(home_goals), int(away_goals), point)
    if label is None:
        raise ValueError(
            f"{definition.key} at line {point} does not settle into two states "
            f"({definition.labels}); it pushes or splits the stake"
        )
    return definition.labels[definition.outcomes.index(outcome_name)] == label


def settle_prediction(prediction: dict, *, definition: MarketDefinition):
    """Settle one open prediction, or return None if it is not settleable.

    None is the answer for a match that has not been played, or has been played
    and not yet published. Both are "wait", and neither is a void — a void is a
    positive statement that the match will not settle, and it must come from
    the fixture's status rather than from an absence.
    """
    stake = float(prediction["stake"])
    price = float(prediction["odds_at_prediction"])

    if prediction.get("status") in VOID_STATUSES:
        return settle_one(stake=stake, price=price, won=False, voided=True)
    if prediction["home_goals"] is None or prediction["away_goals"] is None:
        return None
    return settle_one(
        stake=stake,
        price=price,
        won=outcome_won(
            definition,
            prediction["outcome_name"],
            prediction["home_goals"],
            prediction["away_goals"],
        ),
    )


def run(
    conn, league_key: str, *, market: str = MATCH_ODDS, now: datetime | None = None
) -> dict[str, int | float]:
    """Settle everything settleable for one market. Returns a tally.

    The tally counts `pending` explicitly. A run that settles nothing because
    nothing has finished and a run that settles nothing because the results
    table is empty look identical from a bare success message, and only one of
    them is fine.
    """
    definition = MARKETS[market]
    tally = {
        "won": 0, "lost": 0, "void": 0, "pending": 0, "overdue": 0,
        "profit": 0.0, "resets": 0,
    }
    cutoff = (now or datetime.now(UTC)) - timedelta(days=OVERDUE_DAYS)

    balance = db.current_bankroll(conn, league_key, definition.key)
    for prediction in db.open_predictions(conn, league_key, market_key=definition.key):
        settlement = settle_prediction(prediction, definition=definition)
        if settlement is None:
            tally["pending"] += 1
            kickoff = prediction.get("commence_time")
            # An unknown kickoff is not counted as overdue. It is not evidence
            # the match is late; it is no evidence at all, and this count
            # exists to be believed.
            if kickoff is not None and kickoff < cutoff:
                tally["overdue"] += 1
            continue

        stake = float(prediction["stake"])
        db.insert_settlement(
            conn,
            prediction_id=prediction["id"],
            result=settlement.result.value,
            returned=settlement.returned,
            closing_odds=None,
        )
        tally[settlement.result.value] += 1
        tally["profit"] += profit_of(settlement, stake)

        # Nothing comes back, nothing moves. That covers a loser (whose stake
        # already left the bankroll when the bet was struck) and a zero-stake
        # Phase A shadow prediction — which is still a settled prediction, and
        # the calibration record it feeds is the entire point of Phase A.
        if settlement.returned <= 0:
            continue
        if balance is None:
            balance = DEFAULT_BANKROLL
        balance += settlement.returned
        db.record_bankroll_event(
            conn,
            league_key=league_key,
            market_key=definition.key,
            kind="settle",
            delta=settlement.returned,
            balance_after=balance,
            prediction_id=prediction["id"],
            detail=f"{prediction['outcome_name']} {settlement.result.value}",
        )

    if balance is not None and needs_reset(balance):
        # Section 13: paper mode tops up and logs rather than halting. Pausing
        # on a losing streak would discard the training signal that the streak
        # IS, and the statistics are computed from the full log across resets.
        db.record_bankroll_event(
            conn,
            league_key=league_key,
            market_key=definition.key,
            kind="reset",
            delta=DEFAULT_BANKROLL - balance,
            balance_after=DEFAULT_BANKROLL,
            detail=f"bankroll fell to {balance:.2f}; topped up, learning continues",
        )
        tally["resets"] = 1

    conn.commit()
    return tally


def render(league_key: str, market: str, tally: dict[str, int | float]) -> str:
    settled = int(tally["won"]) + int(tally["lost"]) + int(tally["void"])
    lines = [
        f"Settlement - {league_key}, {market}",
        "",
        (
            f"  settled  {settled}  (won {tally['won']}, "
            f"lost {tally['lost']}, void {tally['void']})"
        ),
        # Reported, never omitted: nothing-settled-because-nothing-finished and
        # nothing-settled-because-no-results-exist look the same otherwise.
        f"  pending  {tally['pending']}  (no published result yet)",
        f"  profit   {tally['profit']:+.2f} units of simulated bankroll",
    ]
    if tally.get("overdue"):
        lines += [
            (
                f"  overdue  {tally['overdue']}  of those kicked off over "
                f"{OVERDUE_DAYS} days ago and still have no result"
            ),
            (
                "           Not a void - a void is a positive statement that "
                "the match will not"
            ),
            (
                "           settle and has to come from the fixture's status. "
                "This is the case"
            ),
            (
                "           that state exists for, and it is the only place "
                "that says so."
            ),
        ]
    if tally["resets"]:
        lines.append(
            "  bankroll topped up: paper mode keeps learning through a drawdown "
            "rather than pausing (Section 13)"
        )
    if not settled and not tally["pending"]:
        lines += ["", "nothing was open to settle"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Settle open paper predictions.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    args = parser.parse_args(argv)

    with db.connect() as conn:
        tally = run(conn, args.league, market=args.market)
    print(render(args.league, args.market, tally))
    return 0


if __name__ == "__main__":
    sys.exit(main())
