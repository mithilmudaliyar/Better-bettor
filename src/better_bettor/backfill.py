"""Historical backfill: download published league-seasons into the archive tables.

A separate command from `ingest` on purpose. `ingest` records what the market is
doing right now and is meant to run on a schedule; this reads a static archive
of finished seasons and is meant to run once per season, by hand.

    uv run python -m better_bettor.backfill epl 2324
    uv run python -m better_bettor.backfill epl 2122 2223 2324
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.canonical import is_modelled_selection
from better_bettor.ingest import store_unmodelled_quotes
from better_bettor.registry import load_registry
from better_bettor.sources import football_data
from better_bettor.sources.base import SourceUnavailable
from better_bettor.storage import db

PROVIDER = football_data.PROVIDER


def current_season(today: date | None = None) -> str:
    """The season football-data is publishing right now, as it writes it.

    A European league season spans two calendar years and the publisher names
    the file for both - "2627" for 2026/27. July is the boundary: anything from
    July onward belongs to the season that ENDS the following year.

    This exists because nothing was loading the in-progress season at all.
    `settle` reads `match_results`, the archive stopped at 2026-05-24, and the
    live loop had been predicting 2026/27 fixtures since it started - so every
    prediction sat unsettled and Phase A could never resolve one, on any league,
    ever. Not a slow path: a closed one.
    """
    today = today or datetime.now(UTC).date()
    start = today.year if today.month >= SEASON_STARTS_IN_JULY else today.year - 1
    return f"{start % 100:02d}{(start + 1) % 100:02d}"


# European seasons roll over in July. Named rather than inlined because the
# boundary month is the whole content of the rule.
SEASON_STARTS_IN_JULY = 7


@dataclass(frozen=True)
class BackfillOutcome:
    """What a backfill actually did, in three states rather than one code.

    An exit code collapses "stored it", "there is nothing to store yet" and
    "the provider broke" into pass/fail, and the caller then reports the middle
    one as whichever neighbour it picked. `cycle` picked "refreshed", so
    Bundesliga logged `season 2627 refreshed` every tick for a season that does
    not exist yet - a report of work that did not happen, which is the shape
    this file keeps finding.
    """

    stored: tuple[str, ...] = ()
    not_published: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return 1 if self.failed else 0

    def describe(self) -> str:
        parts = []
        if self.stored:
            parts.append(f"stored {', '.join(self.stored)}")
        if self.not_published:
            parts.append(f"{', '.join(self.not_published)} not published yet")
        if self.failed:
            parts.append(f"{', '.join(self.failed)} FAILED")
        return "; ".join(parts) or "nothing requested"


def backfill(
    league_key: str, seasons: list[str], *, trigger_reason: str = "manual"
) -> BackfillOutcome:
    """Load published archive seasons into `match_results` and `historical_odds`.

    `trigger_reason` is written to the run log and was hardcoded to "manual".
    `cycle` calls this on every tick - it is the step that made Phase A able to
    exit at all - so essentially every backfill in the log was automatic and
    every one of them claimed a person had run it. Section 22 asks for an
    immutable audit trail, and a trail that misattributes the work is worse
    than one that says it does not know: a reader looking for what the loop did
    on its own would find nothing and conclude it did nothing.
    """
    registry = load_registry()
    league = registry.league(league_key)
    division = league.provider_key(PROVIDER)

    stored: list[str] = []
    not_published: list[str] = []
    failed: list[str] = []
    for season in seasons:
        started = datetime.now(UTC)
        url = football_data.season_url(season, division)
        print(f"\n-> {season} {division} ({url})")
        try:
            archive, raw_csv = football_data.fetch_season(
                season, division, league_key=league.key, team_alias=league.canonical_team,
            )
        except football_data.SeasonNotPublished as exc:
            # Not a failure. The league has not started, and reporting that as
            # one makes every pre-season tick read as broken.
            print(f"   not published yet: {exc}")
            not_published.append(season)
            with db.connect() as conn:
                db.record_run(
                    conn, provider=PROVIDER, outcome="skipped", trigger_reason=trigger_reason,
                    league_key=league_key, detail=str(exc), started_at=started,
                )
                conn.commit()
            continue
        except SourceUnavailable as exc:
            print(f"   unavailable: {exc}")
            failed.append(season)
            with db.connect() as conn:
                db.record_run(
                    conn, provider=PROVIDER, outcome="failed", trigger_reason=trigger_reason,
                    league_key=league_key, detail=str(exc), started_at=started,
                )
                conn.commit()
            continue

        odds = archive.odds
        if not store_unmodelled_quotes():
            # The same switch `ingest` honours, on the same question, because
            # the archive refills what the live path stops recording. The
            # hosted loop backfills the current season every tick, so a filter
            # applied only to live quotes leaves asian_handicap growing on a
            # 500 MB tier forever - and HOSTING.md's sizing already assumed it
            # was gone. Section 4: the refusal is printed, never absorbed.
            odds = [o for o in odds if is_modelled_selection(o.market_key, o.point)]
            dropped = len(archive.odds) - len(odds)
            if dropped:
                print(f"   dropped {dropped} price row(s) for markets nothing models")

        print(f"   parsed {len(archive.results)} results / {len(odds)} price rows")
        for reason in archive.skipped:
            # Section 4: a refusal to record is reported, never absorbed into
            # "there was nothing there".
            print(f"   skipped {reason}")

        with db.connect() as conn:
            db.store_raw_payload(
                conn, provider=PROVIDER, endpoint=url, payload=raw_csv, league_key=league_key,
            )
            db.upsert_match_results(conn, archive.results, source_file=url)
            db.upsert_historical_odds(conn, odds, source_file=url)
            db.record_run(
                conn, provider=PROVIDER, outcome="success", trigger_reason=trigger_reason,
                league_key=league_key, quotes_written=len(odds), started_at=started,
                detail=f"season {season}, {len(archive.skipped)} row(s) skipped",
            )
            conn.commit()
        print(f"   stored season {season}")
        stored.append(season)

    return BackfillOutcome(tuple(stored), tuple(not_published), tuple(failed))


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Backfill a published historical archive.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "seasons", nargs="+", help="season codes as the publisher writes them, e.g. 2324",
    )
    args = parser.parse_args(argv)
    return backfill(args.league, args.seasons).exit_code


if __name__ == "__main__":
    sys.exit(main())
