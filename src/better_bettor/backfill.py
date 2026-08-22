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
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.registry import load_registry
from better_bettor.sources import football_data
from better_bettor.sources.base import SourceUnavailable
from better_bettor.storage import db

PROVIDER = football_data.PROVIDER


def backfill(league_key: str, seasons: list[str]) -> int:
    registry = load_registry()
    league = registry.league(league_key)
    division = league.provider_key(PROVIDER)

    failures = 0
    for season in seasons:
        started = datetime.now(UTC)
        url = football_data.season_url(season, division)
        print(f"\n-> {season} {division} ({url})")
        try:
            archive, raw_csv = football_data.fetch_season(
                season, division, league_key=league.key, team_alias=league.canonical_team,
            )
        except SourceUnavailable as exc:
            print(f"   unavailable: {exc}")
            failures += 1
            with db.connect() as conn:
                db.record_run(
                    conn, provider=PROVIDER, outcome="failed", trigger_reason="manual",
                    league_key=league_key, detail=str(exc), started_at=started,
                )
                conn.commit()
            continue

        print(f"   parsed {len(archive.results)} results / {len(archive.odds)} price rows")
        for reason in archive.skipped:
            # Section 4: a refusal to record is reported, never absorbed into
            # "there was nothing there".
            print(f"   skipped {reason}")

        with db.connect() as conn:
            db.store_raw_payload(
                conn, provider=PROVIDER, endpoint=url, payload=raw_csv, league_key=league_key,
            )
            db.upsert_match_results(conn, archive.results, source_file=url)
            db.upsert_historical_odds(conn, archive.odds, source_file=url)
            db.record_run(
                conn, provider=PROVIDER, outcome="success", trigger_reason="manual",
                league_key=league_key, quotes_written=len(archive.odds), started_at=started,
                detail=f"season {season}, {len(archive.skipped)} row(s) skipped",
            )
            conn.commit()
        print(f"   stored season {season}")

    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Backfill a published historical archive.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "seasons", nargs="+", help="season codes as the publisher writes them, e.g. 2324",
    )
    args = parser.parse_args(argv)
    return backfill(args.league, args.seasons)


if __name__ == "__main__":
    sys.exit(main())
