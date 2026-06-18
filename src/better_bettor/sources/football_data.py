"""Football-Data.co.uk historical archive (Sections 3, 9; audit item 3).

What this is for. Phase 2 needs a training set with real bet-time prices, and
live ingestion will take weeks to accumulate one. This publisher ships free
CSVs — no key, no quota — with results, match stats, and both *opening and
closing* prices from six books plus market Max/Avg aggregates, back to the
1990s. Pinnacle's closing line (`PSCH/PSCD/PSCA`) is the sharpest available
CLV benchmark and is present here.

What this is NOT. Two snapshots per match, not a price path. CLV and an
open->close drift feature are derivable; the Section 8 "market movement over
time" feature is not, and only live ingestion will ever produce it. The records
therefore land in `historical_odds`, not in the append-only tick series — see
the note in schema.sql for why inventing an `observed_at` for them would be
worse than keeping them separate.

Deliberately not an `OddsSource`. That interface promises a current, bettable
price fetched now; this is a published archive of prices that are long gone.
Collapsing the two is exactly the confusion Section 3 separates interfaces to
prevent.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from better_bettor.features import ASIAN_HANDICAP, MATCH_ODDS, TOTALS
from better_bettor.models import (
    MIN_DECIMAL_ODDS,
    HistoricalOdds,
    MatchResult,
    Provenance,
    SourceKind,
    build_event_key,
)
from better_bettor.sources.base import SourceUnavailable

BASE_URL = "https://www.football-data.co.uk/mmz4281"

# Any one of these in the first line marks the publisher's own CSV. Checked
# because a 200 with an HTML body parses to zero matches and reads as a
# season that has not started.
# 404 is the obvious one. 300 is what football-data actually returns for an
# unpublished season - Apache content negotiation offering alternatives -
# and it sat below the old `>= 400` bound, so the HTML error page was parsed
# as a CSV and reported as an empty season.
NOT_PUBLISHED_STATUSES = frozenset({300, 404})

REQUIRED_COLUMNS = ("Div", "Date", "HomeTeam")


class SeasonNotPublished(SourceUnavailable):
    """The league-season file does not exist yet.

    A third state, and it needs to be one. "The provider is broken" calls
    for attention; "this season has not started" calls for patience; and
    "the season had no matches" is a claim about football that neither of
    the first two justifies. Collapsing the middle one into either of the
    others makes a healthy pre-season tick read as a fault every day until
    the league kicks off - or, as it did before this, makes a missing file
    read as a season that happened and was empty.
    """
PROVIDER = "football_data_couk"

# Kickoff times in these files are UK local wall-clock, with no zone marker.
# Reading them as UTC would put every summer fixture an hour early — enough to
# misjudge whether a price was quoted before or after kickoff.
SOURCE_TZ = ZoneInfo("Europe/London")

# Book column prefixes. The publisher's naming is not systematic — Pinnacle is
# "PS" for 1X2 but plain "P" for totals and Asian handicap — so the mapping is
# spelled out per market rather than derived by a pattern that would silently
# attribute a price to the wrong book.
BOOKS_1X2 = {
    "B365": "bet365",
    "BW": "bwin",
    "IW": "interwetten",
    "PS": "pinnacle",
    "WH": "williamhill",
    "VC": "vcbet",
    "Max": "market_max",
    "Avg": "market_avg",
}
BOOKS_OU = {"B365": "bet365", "P": "pinnacle", "Max": "market_max", "Avg": "market_avg"}
BOOKS_AH = {"B365": "bet365", "P": "pinnacle", "Max": "market_max", "Avg": "market_avg"}

# OUR market keys, not the publisher's - this connector writes straight into
# `historical_odds.market_key`, so these have to be the same strings the model
# factory and `load_training_matches` use.
#
# Imported rather than restated. They were three independent spellings of one
# identifier agreeing by coincidence: here, `features`, and a bare "h2h"
# default in `db.load_training_matches`. Rename the market and the archive
# still holds the old string, so the backtest looks up a key no row carries and
# reports "market not measurable - no priced rows in any fold" - which reads as
# a data problem rather than as a rename.
MARKET_1X2 = MATCH_ODDS
MARKET_TOTALS = TOTALS
MARKET_AH = ASIAN_HANDICAP

# Match-level context the publisher ships alongside the score. Kept as a flat
# mapping rather than promoted to columns because the set varies by league and
# season, and a missing column must stay missing rather than become a zero.
STAT_COLUMNS = {
    "HS": "home_shots", "AS": "away_shots",
    "HST": "home_shots_on_target", "AST": "away_shots_on_target",
    "HF": "home_fouls", "AF": "away_fouls",
    "HC": "home_corners", "AC": "away_corners",
    "HY": "home_yellows", "AY": "away_yellows",
    "HR": "home_reds", "AR": "away_reds",
}


@dataclass(frozen=True)
class Archive:
    """One league-season CSV, parsed."""

    results: list[MatchResult]
    odds: list[HistoricalOdds]
    skipped: list[str]  # rows we refused to guess at, with the reason


def season_url(season: str, division: str) -> str:
    """`season` as the publisher writes it ("2324"), `division` its league code
    ("E0" = Premier League), both taken from the registry rather than guessed."""
    return f"{BASE_URL}/{season}/{division}.csv"


def fetch_season(
    season: str,
    division: str,
    *,
    league_key: str,
    team_alias: Callable[[str], str] | None = None,
    client: httpx.Client | None = None,
    timeout: float = 60.0,
) -> tuple[Archive, str]:
    """Download and parse one league-season. Returns the archive and the raw CSV
    text, so the caller can store raw alongside normalized (Section 3)."""
    url = season_url(season, division)
    http = client or httpx.Client(timeout=timeout, follow_redirects=True)
    try:
        response = http.get(url)
    except httpx.HTTPError as exc:
        raise SourceUnavailable(f"{PROVIDER}: request failed for {url}: {exc}") from exc
    if response.status_code in NOT_PUBLISHED_STATUSES:
        raise SeasonNotPublished(
            f"{PROVIDER}: {url} is not published yet (HTTP {response.status_code})"
        )
    if response.status_code != 200:
        # A 404 means that league-season does not exist, which is a different
        # fact from "the season had no matches".
        #
        # `>= 400` was the bound here, and 300 walked through it. Requesting
        # the 2026/27 Bundesliga returned **HTTP 300 Multiple Choices with an
        # HTML body** - Apache content negotiation offering alternatives for a
        # file that is not published yet - and `parse_csv` read the error page,
        # found no data rows, and reported an empty season. The backfill step
        # then logged success. That is a failure to observe collapsing into an
        # observation of nothing, which is the one substitution Section 4
        # exists to prevent, and it would have kept Bundesliga's season
        # unsettleable while every report said the tick had worked.
        raise SourceUnavailable(f"{PROVIDER}: HTTP {response.status_code} for {url}")

    # Status alone is not proof of a CSV. A body that does not carry the
    # publisher's own header is not an empty season either - it is something
    # else entirely, and the parser would report it as zero matches.
    header = response.text.lstrip().splitlines()[0] if response.text.strip() else ""
    if not any(column in header for column in REQUIRED_COLUMNS):
        raise SourceUnavailable(
            f"{PROVIDER}: {url} returned {response.headers.get('content-type', '?')} "
            f"with no recognisable CSV header - not an empty season"
        )

    archive = parse_csv(response.text, league_key=league_key, team_alias=team_alias)
    return archive, response.text


def parse_csv(
    text: str,
    *,
    league_key: str,
    team_alias: Callable[[str], str] | None = None,
    ingested_at: datetime | None = None,
) -> Archive:
    """Pure parser, so it is testable against a recorded file.

    Rows that cannot be identified or scored are skipped *with a reason* rather
    than dropped silently — the publisher pads its files with blank trailing
    rows, and a genuinely malformed row must stay distinguishable from that.
    """
    seen = ingested_at or datetime.now(UTC)
    prov = Provenance(provider=PROVIDER, kind=SourceKind.ODDS, ingested_at=seen)
    alias = team_alias or (lambda name: name)

    results: list[MatchResult] = []
    odds: list[HistoricalOdds] = []
    skipped: list[str] = []

    for row in csv.DictReader(io.StringIO(text)):
        home, away = (row.get("HomeTeam") or "").strip(), (row.get("AwayTeam") or "").strip()
        if not home or not away:
            continue  # the publisher's trailing blank rows

        kickoff, exact = _kickoff(row.get("Date"), row.get("Time"))
        if kickoff is None:
            skipped.append(f"{home} v {away}: unparseable date {row.get('Date')!r}")
            continue

        home, away = alias(home), alias(away)
        home_goals, away_goals = _int(row.get("FTHG")), _int(row.get("FTAG"))
        if home_goals is None or away_goals is None:
            # An unplayed or void fixture. Recording it as 0-0 would invent a
            # draw the model then trains on (Section 22).
            skipped.append(f"{home} v {away}: no full-time score")
            continue

        event_key = build_event_key(league_key, home, away, kickoff)
        results.append(
            MatchResult(
                event_key=event_key,
                league_key=league_key,
                home_team=home,
                away_team=away,
                kickoff=kickoff,
                kickoff_is_exact=exact,
                home_goals=home_goals,
                away_goals=away_goals,
                ht_home_goals=_int(row.get("HTHG")),
                ht_away_goals=_int(row.get("HTAG")),
                stats=_stats(row),
                provenance=prov,
            )
        )
        odds.extend(_odds_for_row(row, event_key=event_key, prov=prov))

    return Archive(results=results, odds=odds, skipped=skipped)


def _odds_for_row(
    row: dict[str, str], *, event_key: str, prov: Provenance
) -> Iterator[HistoricalOdds]:
    """Every priced outcome in one row, across all three markets.

    Column naming: unprefixed columns are opening prices; a `C` infixed into the
    book's code marks the closing price ("B365H" opens, "B365CH" closes).
    """

    def emit(market, outcome, book, open_col, close_col, point=None):
        open_odds, close_odds = _price(row.get(open_col)), _price(row.get(close_col))
        if open_odds is None and close_odds is None:
            return None  # this book did not price this outcome
        return HistoricalOdds(
            event_key=event_key,
            market_key=market,
            outcome_name=outcome,
            bookmaker_key=book,
            point=point,
            open_odds=open_odds,
            close_odds=close_odds,
            provenance=prov,
        )

    for code, book in BOOKS_1X2.items():
        for outcome, letter in (("Home", "H"), ("Draw", "D"), ("Away", "A")):
            quote = emit(MARKET_1X2, outcome, book, f"{code}{letter}", f"{code}C{letter}")
            if quote is not None:
                yield quote

    # Over/Under 2.5 goals. The line is fixed at 2.5 by the column name itself.
    for code, book in BOOKS_OU.items():
        for outcome, sign in (("Over", ">"), ("Under", "<")):
            quote = emit(
                MARKET_TOTALS, outcome, book,
                f"{code}{sign}2.5", f"{code}C{sign}2.5", point=2.5,
            )
            if quote is not None:
                yield quote

    # Asian handicap. The line itself moves between open and close ("AHh" vs
    # "AHCh"), so an opening price and a closing price can belong to *different*
    # handicaps. Where they do, they are emitted as separate rows — pairing them
    # would compare two different bets and call the difference drift.
    open_line, close_line = _float(row.get("AHh")), _float(row.get("AHCh"))
    same_line = open_line is not None and close_line == open_line
    for code, book in BOOKS_AH.items():
        for outcome, letter in (("Home", "H"), ("Away", "A")):
            if same_line:
                quote = emit(
                    MARKET_AH, outcome, book,
                    f"{code}AH{letter}", f"{code}CAH{letter}", point=open_line,
                )
                if quote is not None:
                    yield quote
                continue
            open_odds = _price(row.get(f"{code}AH{letter}"))
            close_odds = _price(row.get(f"{code}CAH{letter}"))
            if open_odds is not None and open_line is not None:
                yield HistoricalOdds(
                    event_key=event_key, market_key=MARKET_AH, outcome_name=outcome,
                    bookmaker_key=book, point=open_line, open_odds=open_odds, provenance=prov,
                )
            if close_odds is not None and close_line is not None:
                yield HistoricalOdds(
                    event_key=event_key, market_key=MARKET_AH, outcome_name=outcome,
                    bookmaker_key=book, point=close_line, close_odds=close_odds, provenance=prov,
                )


def _kickoff(date: str | None, time: str | None) -> tuple[datetime | None, bool]:
    """Returns (UTC kickoff, whether the time was actually published).

    Older seasons carry no Time column. Those become midnight UK time with the
    flag false, so a "hours before kickoff" feature built from them is
    identifiable as imprecise rather than quietly wrong.
    """
    if not date:
        return None, False
    parsed = None
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            parsed = datetime.strptime(date.strip(), fmt)  # noqa: DTZ007 - zone applied below
            break
        except ValueError:
            continue
    if parsed is None:
        return None, False

    exact = bool(time and ":" in time)
    if exact:
        hour, _, minute = time.strip().partition(":")
        try:
            parsed = parsed.replace(hour=int(hour), minute=int(minute))
        except ValueError:
            exact = False
    return parsed.replace(tzinfo=SOURCE_TZ).astimezone(UTC), exact


def _stats(row: dict[str, str]) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    referee = (row.get("Referee") or "").strip()
    if referee:
        stats["referee"] = referee
    for column, name in STAT_COLUMNS.items():
        value = _int(row.get(column))
        if value is not None:
            stats[name] = value
    return stats


def _int(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _float(value: str | None) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _price(value: str | None) -> float | None:
    """A decimal price, or None when the publisher did not have one.

    These files use 0 (and occasionally 1) as a "no price" marker in the Max and
    Avg aggregate columns — a real value in the column, meaning absence. Reading
    it as a price would break the Section 22 sanity bound; reading it as 0 odds
    would imply a certainty and an infinite payout. Both are wrong, so it is
    treated the same as an empty cell.
    """
    parsed = _float(value)
    return parsed if parsed is not None and parsed > MIN_DECIMAL_ODDS else None
