"""Live quotes translated into the vocabulary the model was trained on (Section 6).

The feature store speaks the historical archive's language: market ``h2h`` with
outcomes ``Home``/``Draw``/``Away``, market ``totals`` at the 2.5 line with
``Over``/``Under``. Live providers speak their own: Cloudbet says
``soccer.match_odds/period=ft`` and ``home``; The Odds API says ``h2h`` and
spells the outcome with the club's actual name.

Translating that is the whole job of this module, and it is deliberately a
separate step rather than something the connectors do. A connector's duty is to
record faithfully what a provider said (Section 3); collapsing "home" and
"Manchester City" into one token at ingestion time would destroy the evidence
that they came from different vocabularies, and a mapping bug would then be
undetectable after the fact.

Two rules, both from Section 2's "no silent assumptions":

  - **An unrecognised market or outcome returns None.** It is not guessed at,
    and it is not quietly dropped into a nearby bucket. The caller counts the
    Nones and reports them.
  - **Only mappings observed in a real payload are listed.** A guess that
    happens to be wrong mis-prices a market silently, so a key earns its place
    here by turning up in a stored payload and nowhere else. Cloudbet's totals
    market was the standing example of one that had not: added 2026-08-24 as
    ``soccer.total_goals/period=ft``, after 2,786 of its quotes were found in
    ``odds_quotes`` with ``over``/``under`` at a 2.5 line among them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

from better_bettor.features import MARKETS, MATCH_ODDS, TOTALS
from better_bettor.models import EventStatus

# Provider market key -> our market key. Cloudbet's period suffix is part of the
# identity, not noise: ``period=ft`` and a first-half market are different
# markets that would otherwise collide.
# Provider fixture status -> ours. The same standing rule as the market
# aliases below: **only values seen in a real payload are listed.**
#
# Observed 2026-08-28 by reading stored `raw_payloads` rather than by making a
# request: cloudbet ships `events[].status`, and every one of the 18 events in
# the newest competition document said `TRADING`. the-odds-api and
# football-data ship no event status at all.
#
# This mattered because `Event` had no status field, so nothing carried it,
# so every one of 312 stored events sat at the schema default `scheduled` -
# and `settle.VOID_STATUSES` could therefore never match. Section 12's void
# state was built, tested and structurally unreachable.
#
# **An unrecognised status returns None and is never mapped to a void.** A void
# returns the stake, so voiding on a guess pays money out on one; the fixture
# keeps the safe default and `ingest` reports the failure to translate, exactly
# as it does for an unrecognised market.
EVENT_STATUSES = {
    "TRADING": EventStatus.SCHEDULED,
}


def canonical_status(provider_status: str | None) -> EventStatus | None:
    """Our vocabulary for a provider's fixture status, or None if unrecognised.

    None is a failure to translate, never a fixture state. It is counted and
    reported; it never becomes `postponed`, and it never becomes a void.
    """
    if provider_status is None:
        return None
    return EVENT_STATUSES.get(provider_status.strip().upper())


MARKET_ALIASES = {
    "h2h": MATCH_ODDS,                     # The Odds API
    "soccer.match_odds/period=ft": MATCH_ODDS,  # Cloudbet
    "ML": MATCH_ODDS,                      # odds-api.io
    "totals": TOTALS,                      # The Odds API
    "Totals": TOTALS,                      # odds-api.io
    # Cloudbet quotes every line from 1.25 up; `is_modelled_selection` keeps only 2.5,
    # so the other lines are rejected rather than folded into this one.
    "soccer.total_goals/period=ft": TOTALS,  # Cloudbet
}

# Provider outcome word -> our outcome name, for the markets whose outcomes are
# positional rather than named after a competitor.
_OUTCOME_WORDS = {
    "home": "Home",
    "draw": "Draw",
    "tie": "Draw",
    "away": "Away",
    "over": "Over",
    "under": "Under",
}


def _slug(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def canonical_selection(
    *,
    market_key: str,
    outcome_name: str,
    home_team: str,
    away_team: str,
    point: float | None = None,
    team_alias: Callable[[str], str] | None = None,
) -> tuple[str, str] | None:
    """``(market, outcome)`` in our vocabulary, or None if unrecognised.

    ``home_team``/``away_team`` are needed because The Odds API names the 1X2
    outcomes after the clubs, so "Everton" is the home outcome in one fixture
    and the away outcome in the next.

    ``team_alias`` is the league's alias map, and leaving it out is how this
    broke. The event's team names ARE canonical - the connectors resolve them
    before an event is built, which is what merges two providers onto one
    ``event_key``. The OUTCOME name is not: Section 3 stores what the provider
    actually said, verbatim and on purpose. So the moment the alias layer
    landed, an event read ``Wolves``/``Stoke`` while The Odds API's own quotes
    on it still said ``Wolverhampton Wanderers``/``Stoke City``, the slugs
    stopped matching, and both of that book's team outcomes became translation
    failures. Only ``Draw`` survived, so no Odds API book priced the full
    market and the fixture fell to Cloudbet's single price - below the
    three-book minimum, and declined.

    Measured on the live board the day after the aliases were applied: **79 of
    130 fixtures**, 20 books each thrown away. Both sides are resolved rather
    than only the outcome, so an event row stored before the alias existed is
    matched too; ``canonical_team`` is idempotent on a name it already knows.
    """
    market = MARKET_ALIASES.get(market_key)
    if market is None:
        return None
    definition = MARKETS[market]

    # A market with a line is only the market we modelled at that line. A 3.5
    # goals quote is not a cheap 2.5 quote, and treating it as one would price
    # a bet against the wrong question entirely.
    if definition.point is not None and point != definition.point:
        return None

    word = _OUTCOME_WORDS.get(outcome_name.strip().lower())
    if word is None and market == MATCH_ODDS:
        resolve = team_alias or (lambda name: name)
        slug = _slug(resolve(outcome_name))
        if slug == _slug(resolve(home_team)):
            word = "Home"
        elif slug == _slug(resolve(away_team)):
            word = "Away"

    return (market, word) if word in definition.outcomes else None


def is_modelled_selection(market_key: str, point: float | None) -> bool:
    """Whether a quote belongs to a market this pipeline actually models.

    The LINE is part of that question, not a detail of it. Over/Under 3.5 is a
    different market from Over/Under 2.5 in exactly the way an Asian handicap
    is, so a 3.5 quote we cannot use is not a translation failure — it is a
    market we do not model, and one board carried 46 of them reported as
    failures. Same shape as the ~400-per-event bug, one level down.
    """
    market = MARKET_ALIASES.get(market_key)
    if market is None:
        return False
    modelled_point = MARKETS[market].point
    return modelled_point is None or point == modelled_point


def board_from_rows(
    rows: Iterable[tuple[str, str, str, float | None, float, datetime]],
    *,
    home_team: str,
    away_team: str,
    market: str = MATCH_ODDS,
    team_alias: Callable[[str], str] | None = None,
) -> tuple[dict[str, dict[str, dict[str, float | None]]], int]:
    """Latest live price per book and outcome, shaped for the feature store.

    Rows are ``(bookmaker_key, market_key, outcome_name, point, decimal_odds,
    observed_at)`` in any order. Returns the board plus a count of rows that
    could not be translated, so an unmapped market shows up as a number rather
    than as a board that is quietly missing a book.

    The price lands under ``"open"``. That is a deliberate, and imperfect,
    choice: the model was trained on opening prices, so this is the slot whose
    coefficient it learned. A price seen three days before kickoff is not an
    opening price, and the mismatch is real â€” it is recorded here rather than
    hidden, and it is one of the things Phase A observation exists to measure.
    """
    board: dict[str, dict[str, dict[str, float | None]]] = {}
    seen_at: dict[tuple[str, str], datetime] = {}
    unmapped = 0

    for book, market_key, outcome_name, point, price, observed_at in rows:
        selection = canonical_selection(
            market_key=market_key,
            outcome_name=outcome_name,
            home_team=home_team,
            away_team=away_team,
            point=point,
            team_alias=team_alias,
        )
        if selection is None:
            # Only a market we DO model, whose outcome we could not resolve, is
            # a failure. A row from a market we do not model is not broken — it
            # is an Asian handicap or a goalscorer line, and Cloudbet ships
            # hundreds per fixture. Counting those made every event report ~400
            # translation failures and buried the one that would matter.
            if is_modelled_selection(market_key, point):
                unmapped += 1
            continue
        if selection[0] != market:
            continue
        _, outcome = selection
        previous = seen_at.get((book, outcome))
        if previous is not None and previous >= observed_at:
            continue
        seen_at[(book, outcome)] = observed_at
        board.setdefault(book, {})[outcome] = {"open": float(price), "close": None}

    return board, unmapped
