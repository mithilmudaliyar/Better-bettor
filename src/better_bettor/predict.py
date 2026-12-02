"""Phase A/B prediction runner, wired to live odds (Sections 11, 12).

    uv run python -m better_bettor.predict epl
    uv run python -m better_bettor.predict epl --market totals

What this does, in order: train on the full archive, read the live board for
every fixture inside the horizon, predict, and write one row per outcome to the
append-only prediction log.

Two things it deliberately does NOT do.

**It does not bet in Phase A.** Section 11's observation phase logs shadow
predictions at a stake of zero. That is not a formality — the purpose is to
accumulate a calibration record on live prices before any stake depends on it,
and a market cannot exit Phase A until that record exists and is good.

**It does not log only the selection it likes.** Every outcome is logged with
the price it could have been taken at. Logging only the picks would produce a
calibration curve over a self-selected sample — exactly the sample where the
model is most confident and least representative — and Phase A's exit is graded
on calibration.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

from better_bettor import champion, reconcile
from better_bettor.backtest import _feature_names, _fit, _value
from better_bettor.canonical import board_from_rows
from better_bettor.features import (
    MARKETS,
    MATCH_ODDS,
    MarketDefinition,
    UpcomingRow,
    build_features,
    upcoming_features,
)
from better_bettor.paper import (
    DEFAULT_BANKROLL,
    Phase,
    Selection,
    scale_for_correlation,
    stake_for,
)
from better_bettor.registry import load_registry
from better_bettor.service import CONFIGURED_INTERVAL_SECONDS
from better_bettor.storage import db

# How far ahead to predict. The model learned an opening price days before
# kickoff; a board three weeks out is a different animal wearing the same
# column name.
DEFAULT_HORIZON_HOURS = 72

# The outer bound: is the newest board recent enough to be a board at all?
#
# It used to be a flat 6 hours, which silently made this module undiagnosable.
# The loop ticks every 28 hours, so between ticks the freshest stored quote is
# up to a full cadence old and EVERY fixture on EVERY league reported "no live
# price within the age bound". Measured 2026-08-28: the newest quote per league
# ran 12.8 h to 25.6 h against a 6 h bound, so a bare `predict <league>` - the
# zero-quota diagnostic CLAUDE.md reaches for after every regression, and the
# command that recovered 147 observations after the alias defect - could only
# work in the ~6 h after a tick, and returned the same sentence as a real
# outage the other 79% of the time.
#
# The flag survives for one-offs. The number does not live in a human's memory:
# that is the deferral `--interval` already was, and CLAUDE.md's rule is that
# the run where the number is forgotten is the run that lies.
#
# 1.5 cadences is the midpoint between one tick (accept) and two (reject).
DEFAULT_MAX_QUOTE_AGE_MINUTES = int(1.5 * CONFIGURED_INTERVAL_SECONDS / 60)

# The inner bound: was this book in the most recent refresh of THIS event?
#
# The outer bound cannot answer that, and widening it alone would have let a
# book absent from the latest tick sit on the board at a one-cadence-old price
# - which is exactly what `db.latest_quote_rows` exists to prevent, arriving
# through the fix for the other question. So the two are separated: the outer
# one is measured against now, this one against the event's own newest
# observation, which makes it independent of the cadence entirely.
#
# Measured rather than guessed: a whole nine-league two-provider tick lands
# inside ONE minute (2026-08-27 03:34, 42,376 quotes). 30 minutes is generous
# for a slow fetch and two orders of magnitude below any cadence.
REFRESH_GRACE_MINUTES = 30

# The model's dominant input is the de-vigged consensus across books, so a
# fixture priced by one or two books is not a cheap version of a fixture priced
# by twenty — it is a fixture whose main feature does not exist. Two books is
# the minimum at which `consensus_spread_*` means anything at all.
MIN_BOOKS_FOR_CONSENSUS = 3


@dataclass(frozen=True)
class Pick:
    """One outcome of one fixture, priced and sized."""

    row: UpcomingRow
    outcome_name: str
    probability: float
    price: float
    bookmaker_key: str
    stake: float

    @property
    def edge(self) -> float:
        return self.probability * self.price - 1.0

    @property
    def market_probability(self) -> float | None:
        """What the market thought, de-vigged, at this moment.

        The cross-book consensus - the same feature the model was given, so the
        edge computed against it later is the edge the model actually claimed.
        Logged rather than recomputed downstream because it cannot be recovered
        from the stored row: `price` is the BEST price across books, and
        de-vigging a set of best prices de-vigs a book with no overround.

        None when the feature is missing, and it stays None. A fixture too
        thinly priced for a consensus has no market probability, which is not
        the same as one of 0.5.
        """
        value = self.row.features.get(f"consensus_prob_{self.outcome_name.lower()}")
        return None if value is None else float(value)

    @property
    def idempotency_key(self) -> str:
        """Same fixture, same outcome, same book, same price -> same key.

        The price is part of it deliberately. Re-running the loop against an
        unchanged board must not log a second identical prediction, but a
        genuinely moved line IS new information and belongs in the log as a
        second observation rather than being swallowed as a duplicate.
        """
        return (
            f"{self.row.event_key}|{self.outcome_name}|{self.bookmaker_key}|"
            f"{self.price:.4f}"
        )


def _explanations(
    model, row, names: list[str], definition: MarketDefinition, probabilities
) -> list[str]:
    """Section 16's plain-English reasoning for one fixture's outcomes.

    Wired here rather than into `dashboard` because this is the only place that
    holds all four things the maths needs at once - the fitted pipeline, the
    feature row, the column order and the class index. The dashboard reads
    stored prediction rows and would have to retrain a model per market to say
    anything, which is why `explain` sat unreached: every caller that wanted it
    was the wrong caller.

    Opt-in, because the loop logs a note COUNT and 96 sentences a tick would
    bury the notes that report a problem.
    """
    from better_bettor.explain import contributions, reason_for

    out = []
    for index, outcome in enumerate(definition.outcomes):
        try:
            top = contributions(model, row.features, names, class_index=index)
        except (TypeError, ValueError) as exc:
            # explain refuses a non-linear pipeline rather than approximating.
            # Say so once and keep predicting - an absent explanation must not
            # stop a prediction being logged.
            return [f"{row.event_key}: no explanation available - {exc}"]
        out.append(
            f"{row.event_key} {outcome}: "
            + reason_for(outcome, float(probabilities[index]), top)
        )
    return out


def best_offer(
    board: dict[str, dict[str, dict[str, float | None]]], outcome_name: str
) -> tuple[str, float] | None:
    """The book offering the most for one outcome, and what it offers.

    Which book matters, not just the number: a stake is placed somewhere, and a
    prediction logged against "the best price" with no attribution cannot later
    be compared to that book's closing line for CLV (Section 19).
    """
    offers = [
        (book, float(price))
        for book, outcomes in board.items()
        if (price := outcomes.get(outcome_name, {}).get("open")) is not None
        and float(price) > 1.0
    ]
    return max(offers, key=lambda pair: pair[1]) if offers else None


def picks_for(
    row: UpcomingRow,
    probabilities: dict[str, float],
    board: dict[str, dict[str, dict[str, float | None]]],
    *,
    definition: MarketDefinition,
    phase: Phase,
    bankroll: float,
    settled_bets: int,
) -> list[Pick]:
    """Every outcome of one fixture, sized for the phase it is in.

    Phase A stakes zero on all of them. Phase B stakes only where the model
    thinks the price is wrong in its favour, then scales that fixture's stakes
    down together if they add up past the per-event cap — match odds and totals
    on one game are not independent bets, and Kelly assumes they are
    (Section 13).
    """
    priced = [
        (name, float(probabilities[name]), offer)
        for name in definition.outcomes
        if (offer := best_offer(board, name)) is not None
    ]
    if phase is Phase.OBSERVE:
        return [
            Pick(row, name, probability, price, book, stake=0.0)
            for name, probability, (book, price) in priced
        ]

    stakes = {
        name: stake_for(
            Selection(row.event_key, definition.key, name, probability, price),
            bankroll=bankroll,
            settled_bets=settled_bets,
        )
        for name, probability, (_book, price) in priced
    }
    scaled = scale_for_correlation(stakes, bankroll=bankroll)
    return [
        Pick(row, name, probability, price, book, stake=scaled[name])
        for name, probability, (book, price) in priced
    ]


def model_version(market: str, rows: int, trained_through: datetime) -> str:
    """Identifies the fitted model in the audit trail (Section 22).

    Descriptive rather than a hash, deliberately: the three things that actually
    change a prediction here are the market, how much history was fitted, and
    where that history stopped. A hash would be unique and tell a reader
    nothing.
    """
    return f"logreg-{market}-n{rows}-through{trained_through:%Y%m%d}"


def run(
    conn,
    league_key: str,
    *,
    market: str = MATCH_ODDS,
    horizon_hours: int = DEFAULT_HORIZON_HOURS,
    max_age_minutes: int = DEFAULT_MAX_QUOTE_AGE_MINUTES,
    dry_run: bool = False,
    explain: bool = False,
) -> tuple[list[Pick], list[str]]:
    """Predict every upcoming fixture. Returns the picks and any notes.

    Notes are the things that went wrong without being exceptions: a fixture
    with no live price, a board whose market could not be translated, a team
    with no history. Section 4's rule is that these get reported, never quietly
    folded into "no picks today".

    `explain=True` adds Section 16's plain-English reasoning for every outcome
    to the notes. Off by default: the service logs a note COUNT, and 96
    sentences a tick would bury the notes that report a problem.
    """
    definition = MARKETS[market]
    notes: list[str] = []

    matches, odds = db.load_training_matches(conn, league_key, market_key=market)
    if not matches:
        return [], [f"no historical matches for {league_key!r}; run backfill first"]
    training = build_features(matches, odds, market=market)
    if not training:
        return [], [f"no training rows for {league_key!r}/{market}"]

    names = _feature_names(training, use_kickoff_only=False)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in training], dtype=float)

    # A column with no observed value anywhere in training is a train/serve
    # skew, not a weak feature. sklearn's imputer DROPS such a column, so the
    # live board's value for it is discarded silently and the model predicts off
    # whatever is left while appearing to use a price. Same shape as the
    # book-population skew Phase 3 found, and the same answer: refuse, and say
    # which column (Section 2 - insufficient data is reported, never proxied).
    blind = [n for j, n in enumerate(names) if bool(np.isnan(x[:, j]).all())]
    if blind:
        return [], [
            (
                f"{league_key}/{market}: trained with no observed value for "
                f"{', '.join(blind)} - the live board prices it and the model "
                "cannot use it, so this would be a model predicting off a blank"
            )
        ]

    y = np.array([definition.labels.index(r.label) for r in training])
    # Section 10 decides which model drives picks, and until this line nothing
    # read that decision: `model_versions` was written by promotion and
    # `db.current_champion` had no caller anywhere. The default was fitted
    # forever regardless of what had been promoted.
    spec, champion_version = champion.spec_for(conn, league_key, market)
    lo = 0 if spec.window is None else max(0, len(x) - spec.window)
    if lo:
        # `build_features` walks in kickoff order, so the tail is the recent
        # window - the same slice `champion._fit_spec` grades.
        notes.append(
            f"champion {champion_version} fits a {spec.window}-row rolling "
            f"window: {len(x) - lo} of {len(x)} training rows"
        )
    elif champion_version is not None:
        notes.append(f"champion {champion_version}: {spec.describe()}")
    model = _fit(x[lo:], y[lo:], seed=spec.seed, calibrate=spec.calibrate)
    version = champion_version or model_version(
        market, len(training) - lo, max(r.kickoff for r in training)
    )

    fixtures = db.load_upcoming_fixtures(conn, league_key, within_hours=horizon_hours)
    if not fixtures:
        return [], [f"no fixtures for {league_key!r} within {horizon_hours}h"]

    registry = load_registry()
    # One fixture, one key. Events written before an alias landed are still
    # stored under the old key and still come back here, where they can only
    # ever produce a skipped-for-no-live-price note - one per dead key, per
    # tick, in the same list as the notes that report a real problem.
    fixtures = reconcile.drop_superseded_duplicates(fixtures, league_key, registry)

    league = registry.leagues.get(league_key)
    team_alias = league.canonical_team if league is not None else None

    boards, board_ages, board_notes = _live_boards(
        conn,
        fixtures,
        market=market,
        max_age_minutes=max_age_minutes,
        # The same alias map the features need, for the same reason one layer
        # down: a merged event carries the archive's spelling of a club and The
        # Odds API's quotes on it still carry the provider's, so without this
        # every one of that provider's team outcomes is a translation failure.
        team_alias=team_alias,
    )
    notes.extend(board_notes)

    upcoming = []
    for row in upcoming_features(
        matches,
        fixtures,
        boards,
        market=market,
        # The archive stores canonical team names and a live fixture carries the
        # provider's. Without this the model saw a blank history for every club
        # the two spell differently.
        team_alias=team_alias,
    ):
        if row.event_key not in boards:
            continue
        books = row.features.get("books_priced")
        if books is None or books < MIN_BOOKS_FOR_CONSENSUS:
            # Not a weaker prediction — a prediction with its main input
            # missing. The imputer would fill the training median and the model
            # would return a confident number off a blank (Section 2).
            notes.append(
                f"{row.event_key}: only {books or 0:.0f} book(s) price the full "
                f"market, below the {MIN_BOOKS_FOR_CONSENSUS} needed for a "
                "consensus - not predicted"
            )
            continue
        upcoming.append(row)
    if not upcoming:
        return [], [*notes, "no fixture had a usable live board"]

    phase = _phase_of(conn, league_key, definition.key, dry_run=dry_run)
    bankroll = db.current_bankroll(conn, league_key, definition.key)
    settled = _settled_count(conn, league_key, definition.key)

    matrix = np.array(
        [[_value(r.features.get(n)) for n in names] for r in upcoming], dtype=float
    )
    predicted = model.predict_proba(matrix)

    picks: list[Pick] = []
    for row, probabilities in zip(upcoming, predicted, strict=True):
        if explain:
            notes.extend(
                _explanations(model, row, names, definition, probabilities)
            )
        if row.insufficient_history:
            notes.append(
                f"{row.event_key}: a team has no form history - predicted, but "
                "outside the distribution the model was trained on"
            )
        picks.extend(
            picks_for(
                row,
                dict(zip(definition.outcomes, probabilities, strict=True)),
                boards[row.event_key],
                definition=definition,
                phase=phase,
                bankroll=bankroll if bankroll is not None else DEFAULT_BANKROLL,
                settled_bets=settled,
            )
        )

    if dry_run:
        notes.append(f"dry run: {len(picks)} pick(s) computed, nothing written")
    else:
        picks, held = _fresh_enough_to_log(picks, board_ages)
        if held:
            notes.append(
                f"{held} pick(s) computed but NOT logged: the board they price "
                f"is older than the {CONFIGURED_INTERVAL_SECONDS / 3600:.0f}h "
                "cadence, so the price is not one that was available now"
            )
        logged = _log(conn, picks, version=version, phase=phase, market_key=definition.key)
        notes.append(f"logged {logged} new prediction(s) of {len(picks)}")
    return picks, notes


def _fresh_enough_to_log(picks, board_ages):
    """Reading a stale board is diagnosis; WRITING one is a false ledger row.

    The outer bound had to widen past one cadence so `predict` could be run
    between ticks at all - and that same bound decides what gets logged. A
    prediction row says an outcome was available at this price at
    `predicted_at`, and against a board from the previous tick that is not
    true: the price is a real one that WAS on offer, which is the most
    convincing kind of wrong.

    It is reachable on the ordinary failure path, not a hypothetical: `cycle`
    runs `predict` even when `ingest` failed, deliberately - a provider outage
    is no reason to skip the steps after it - and the board is then the last
    tick's. The old 6-hour bound blocked this by accident, as a side effect of
    being too tight to run by hand.

    Phase A stakes zero so nothing financial turns on it today. Phase B, which
    is projected to start in October, sizes a stake from this price.

    One cadence, not the reading bound: a board younger than that came from
    the most recent scheduled refresh, which is the strongest statement about
    availability this system can make. An age it could not measure holds the
    pick - an absent measurement is not a fresh one, as everywhere else here.
    """
    limit = CONFIGURED_INTERVAL_SECONDS / 3600
    fresh = [p for p in picks if board_ages.get(p.row.event_key, limit + 1) <= limit]
    return fresh, len(picks) - len(fresh)


def _age_note(stored, max_age_minutes: int) -> str:
    """Say how old the board actually is, because "past the bound" hid a fact.

    One sentence was covering two situations a reader must be able to tell
    apart: the loop has not ticked yet (normal, and at a 28-hour cadence it is
    the usual state) and this fixture is genuinely unpriced (a defect, and the
    shape of every regression in CLAUDE.md). Both printed the same words on
    every fixture of every league, so the sentence that reports the worst
    failure this system has is the sentence it prints when nothing is wrong.

    `stored` is what the OUTER bound returned, so an empty list means the whole
    board is past it - and its age cannot be stated from rows that were not
    returned. Unmeasured says unmeasured; it does not become zero.
    """
    if not stored:
        return f"stored anywhere within {max_age_minutes / 60:.1f}h"
    age = (datetime.now(UTC) - max(row[5] for row in stored)).total_seconds() / 3600
    return f"in the newest refresh ({age:.1f}h old)"


def _current_refresh(rows, *, grace_minutes: int = REFRESH_GRACE_MINUTES):
    """Only the books that were present in this event's most recent refresh.

    The outer age bound asks whether the board is recent; this asks whether a
    given BOOK is on it. They are different questions and the flat 6-hour bound
    was answering both by accident - which is why widening it for the first
    would have broken the second, letting a book that stopped quoting a whole
    cadence ago sit on the board at a real price that was true once.

    Measured against the event's own newest observation rather than against
    now, so it does not need to know the cadence and does not change when the
    cadence does. Inside the loop the newest quote is seconds old and this is
    exactly the guard the 6-hour bound used to be; run by hand a day later it
    is still exactly that guard, which the 6-hour bound could not be.
    """
    if not rows:
        return rows
    newest = max(row[5] for row in rows)
    cutoff = newest - timedelta(minutes=grace_minutes)
    return [row for row in rows if row[5] >= cutoff]


def _live_boards(conn, fixtures, *, market: str, max_age_minutes: int, team_alias=None):
    boards: dict[str, dict[str, dict[str, dict[str, float | None]]]] = {}
    ages: dict[str, float] = {}
    notes: list[str] = []
    now = datetime.now(UTC)
    for fixture in fixtures:
        key = fixture["event_key"]
        stored = db.latest_quote_rows(conn, key, max_age_minutes=max_age_minutes)
        rows = _current_refresh(stored)
        if rows:
            ages[key] = (now - max(row[5] for row in rows)).total_seconds() / 3600
        board, unmapped = board_from_rows(
            rows,
            home_team=fixture["home_team"],
            away_team=fixture["away_team"],
            market=market,
            team_alias=team_alias,
        )
        if unmapped:
            notes.append(f"{key}: {unmapped} quote(s) could not be translated")
        if board:
            boards[key] = board
        else:
            notes.append(
                f"{key}: no live {market} price {_age_note(stored, max_age_minutes)}"
                ", skipped"
            )
    return boards, ages, notes


def _phase_of(conn, league_key: str, market_key: str, *, dry_run: bool) -> Phase:
    """The market's current phase, starting it in observation if it is new.

    A market that has never been seen enters Phase A here, with the entry
    recorded. Section 11 gates per market and league, so a new market does not
    inherit a sibling's standing — it starts by watching, like every other one
    did.
    """
    current = db.current_phase(conn, league_key, market_key)
    if current is not None:
        return Phase(current[0])
    if not dry_run:
        db.record_phase(
            conn,
            league_key=league_key,
            market_key=market_key,
            phase=Phase.OBSERVE.value,
            reason="first prediction run: observation only, zero stakes",
        )
    return Phase.OBSERVE


def _settled_count(conn, league_key: str, market_key: str) -> int:
    """Settled bets so far, which is what the Kelly ramp is measured in
    (Section 12) — evidence that the probabilities are calibrated, not elapsed
    time."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) FROM settlements s
            JOIN predictions p ON p.id = s.prediction_id
            WHERE p.league_key = %s AND p.market_key = %s AND p.stake > 0
            """,
            (league_key, market_key),
        )
        return int(cur.fetchone()[0])


def _log(conn, picks: list[Pick], *, version: str, phase: Phase, market_key: str) -> int:
    """Write the picks, and move the bankroll for any that carry a stake.

    The stake leaves the bankroll when the bet is struck, not when it settles.
    Booking it at settlement would make the ledger show money that is already
    committed as still available, and every stake sized as a fraction of it
    would be sized off a number that is not true.
    """
    balance = db.current_bankroll(conn, picks[0].row.league_key, market_key)
    if balance is None:
        balance = DEFAULT_BANKROLL
        db.record_bankroll_event(
            conn,
            league_key=picks[0].row.league_key,
            market_key=market_key,
            kind="open",
            delta=balance,
            balance_after=balance,
            detail=f"opened for {version}",
        )

    # One bet per selection. A moved price is a new observation and is still
    # logged (the idempotency key includes the price on purpose), but it is the
    # SAME bet: staking it every tick bought efl_champ 276 stakes on 159
    # selections in its first seven weeks of Phase B.
    staked = db.staked_selections(
        conn, picks[0].row.league_key, market_key,
        sorted({p.row.event_key for p in picks if p.stake > 0}),
    ) if any(p.stake > 0 for p in picks) else set()
    picks = [
        replace(p, stake=0.0) if (p.row.event_key, p.outcome_name) in staked else p
        for p in picks
    ]

    written = 0
    for pick in picks:
        prediction_id = db.insert_prediction(
            conn,
            event_key=pick.row.event_key,
            league_key=pick.row.league_key,
            market_key=market_key,
            outcome_name=pick.outcome_name,
            model_version=version,
            phase=phase.value,
            probability=pick.probability,
            odds_at_prediction=pick.price,
            bookmaker_key=pick.bookmaker_key,
            stake=pick.stake,
            market_probability=pick.market_probability,
            # Reported as a tick-log note since Phase 3 and discarded there,
            # so Section 15's panel ranked these fixtures with no way to say
            # the model was outside its training distribution on them.
            insufficient_history=pick.row.insufficient_history,
            idempotency_key=pick.idempotency_key,
        )
        if prediction_id is None:
            continue  # already logged; not progress, and not a second stake
        written += 1
        if pick.stake > 0:
            balance -= pick.stake
            db.record_bankroll_event(
                conn,
                league_key=pick.row.league_key,
                market_key=market_key,
                kind="stake",
                delta=-pick.stake,
                balance_after=balance,
                prediction_id=prediction_id,
                detail=f"{pick.outcome_name} @ {pick.price} ({pick.bookmaker_key})",
            )
    conn.commit()
    return written


def render(picks: list[Pick], notes: list[str]) -> str:
    lines: list[str] = []
    if picks:
        phase_label = "shadow (stake 0)" if all(p.stake == 0 for p in picks) else "paper"
        lines += [
            f"{len(picks)} prediction(s), {phase_label}",
            "",
            (
                f"{'kickoff':<17}{'fixture':<44}{'outcome':<8}{'p':>7}"
                f"{'price':>8}{'edge':>8}{'stake':>9}  book"
            ),
        ]
        for pick in picks:
            fixture = f"{pick.row.home_team} v {pick.row.away_team}"
            lines.append(
                f"{pick.row.kickoff:%Y-%m-%d %H:%M}  {fixture:<44}"
                f"{pick.outcome_name:<8}{pick.probability:7.3f}{pick.price:8.2f}"
                f"{pick.edge:+8.1%}{pick.stake:9.2f}  {pick.bookmaker_key}"
            )
    else:
        lines.append("no predictions")

    if notes:
        # Never merged into the table. A fixture that was skipped is not a
        # fixture with no edge, and the two must not look alike (Section 4).
        lines += ["", "notes"]
        lines += [f"  - {note}" for note in notes]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="Predict upcoming fixtures against live odds (Phase A/B)."
    )
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON_HOURS,
                        help="how many hours ahead to predict")
    parser.add_argument("--max-quote-age", type=int,
                        default=DEFAULT_MAX_QUOTE_AGE_MINUTES,
                        help="ignore quotes older than this many minutes")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute and print, write nothing")
    parser.add_argument("--explain", action="store_true",
                        help="Section 16 reasoning for every outcome")
    args = parser.parse_args(argv)

    with db.connect() as conn:
        picks, notes = run(
            conn,
            args.league,
            market=args.market,
            horizon_hours=args.horizon,
            max_age_minutes=args.max_quote_age,
            dry_run=args.dry_run,
            explain=args.explain,
        )
    print(render(picks, notes))
    return 0 if picks else 1


if __name__ == "__main__":
    sys.exit(main())
