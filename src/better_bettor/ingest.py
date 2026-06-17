"""One-shot ingest: fetch -> validate -> store (Phase 1 end to end).

Deliberately a single pass, not a loop. The always-on background service is
Phase 6; running this by hand first means the pipeline is proven before
anything runs unattended.

    uv run python -m better_bettor.ingest epl
    uv run python -m better_bettor.ingest epl --provider the_odds_api
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.registry import load_registry
from better_bettor.sources.base import OddsSource, OddsSourcePool, SourceUnavailable
from better_bettor.sources.cloudbet import CloudbetSource
from better_bettor.sources.odds_api_io import OddsApiIoSource
from better_bettor.sources.the_odds_api import TheOddsApiSource
from better_bettor.storage import db
from better_bettor.validation import (
    check_price_shift,
    validate_events,
    validate_quotes,
)

PROVIDER_ENV = {
    "cloudbet": "CLOUDBET_AFFILIATE_KEY",
    "the_odds_api": "ODDS_API_KEY",
    # Named for the second key that was parked in .env before its provider was
    # identified; kept as-is so the .env the user already has keeps working.
    "odds_api_io": "ODDSAPI_ALT_KEY",
}


def build_source(provider: str) -> OddsSource:
    key = os.environ.get(PROVIDER_ENV.get(provider, ""))
    if not key:
        raise SourceUnavailable(
            f"{provider} has no API key ({PROVIDER_ENV.get(provider)} unset in .env)"
        )
    if provider == "cloudbet":
        return CloudbetSource(key)
    if provider == "the_odds_api":
        return TheOddsApiSource(key)
    if provider == "odds_api_io":
        return OddsApiIoSource(key)
    raise SourceUnavailable(f"no connector implemented for provider {provider!r}")


def ingest(league_key: str, providers: list[str] | None = None) -> int:
    registry = load_registry()
    league = registry.league(league_key)
    chosen = providers or list(registry.odds_providers)

    sources: list[OddsSource] = []
    for provider in chosen:
        if provider not in league.provider_keys:
            print(f"  skip {provider}: no league key for {league_key} in the registry")
            continue
        try:
            sources.append(build_source(provider))
        except SourceUnavailable as exc:
            print(f"  skip {provider}: {exc}")

    if not sources:
        print(f"No usable odds source for {league_key}.")
        return 1

    pool = OddsSourcePool(sources)
    started = datetime.now(UTC)

    # The pool tries providers in priority order; each connector needs that
    # provider's own name for the league, so resolution happens per source.
    for source in pool.sources:
        provider_league = league.provider_key(source.provider)
        print(f"\n-> {source.provider} ({provider_league})")
        try:
            # provider_league addresses the API; league.key is what event_key is
            # built from, so both providers reconcile to one event.
            events, quotes = source.fetch_odds(
                provider_league, canonical_key=league.key, team_alias=league.canonical_team,
            )
        except SourceUnavailable as exc:
            print(f"   unavailable: {exc}")
            with db.connect() as conn:
                db.record_run(
                    conn, provider=source.provider, outcome="failed",
                    league_key=league_key, detail=str(exc), started_at=started,
                )
                conn.commit()
            continue

        ev = validate_events(events)
        qt = validate_quotes(quotes, max_staleness=None)
        print(f"   parsed {len(events)} events / {len(quotes)} quotes")
        # Held back and flagged are different outcomes and this line counted
        # issues, which is neither. Not every issue rejects its record: the
        # Section 4 price-shift gate "flags and never filters" by design, and
        # an untranslatable fixture status leaves the event accepted because
        # the prices are fine and only the question of whether the match is
        # still on is unknown. Reporting those as held back overstates what
        # was refused, and a reader who trusts the number is looking for
        # missing rows that are all present.
        rejected = (len(events) - len(ev.accepted)) + (len(quotes) - len(qt.accepted))
        flagged = len(ev.issues) + len(qt.issues) - rejected
        if rejected:
            print(f"   held back {rejected} record(s) for review")
        if flagged:
            print(f"   flagged {flagged} accepted record(s) for review")

        with db.connect() as conn:
            # Raw first: if normalization is later found to be wrong, the
            # observation itself is still on disk (Section 3).
            if source.last_raw is not None:
                db.store_raw_payload(
                    conn, provider=source.provider, endpoint=source.last_raw.endpoint,
                    payload=source.last_raw.payload, league_key=league_key,
                    http_status=source.last_raw.http_status,
                )
            db.upsert_events(conn, ev.accepted)
            written = db.insert_quotes(conn, qt.accepted)
            # Section 4's outlier gate, which had never once run: the spec
            # asks for it "at ingestion", `check_price_shift` was written and
            # tested to do it, and nothing called the function. Zero
            # `outlier_shift` rows had ever reached the suspect log.
            #
            # Compared against the PREVIOUS observation of the same selection
            # at the same book, so it measures one book changing its mind
            # rather than the spread between two books. It flags and never
            # filters - a big genuine move is exactly what a real injury does,
            # and the quote is already stored by the time this runs.
            shifts = []
            for event_key, market, outcome, book, previous, current in (
                db.consecutive_price_changes(
                    conn, source.provider, league_key, since=started
                )
            ):
                issue = check_price_shift(previous, current)
                if issue is None:
                    continue
                # The bare issue knows the two prices and nothing about which
                # selection moved, which makes it unactionable in a log.
                shifts.append(
                    replace(
                        issue,
                        provider=source.provider,
                        event_key=event_key,
                        detail=f"{market}/{outcome} at {book}: {issue.detail}",
                    )
                )
            db.log_validation_issues(
                conn, ev.issues + qt.issues + shifts, league_key=league_key
            )
            db.record_run(
                conn, provider=source.provider, outcome="success", league_key=league_key,
                quotes_written=written, quota_remaining=source.quota.remaining,
                started_at=started,
            )
            conn.commit()

        quota = source.quota.remaining
        print(f"   stored {written} new quote(s)"
              + (f" | quota remaining: {quota}" if quota is not None else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="One-shot odds ingest.")
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "--provider", action="append", dest="providers",
        help="limit to this provider (repeatable); default is registry priority order",
    )
    args = parser.parse_args(argv)
    return ingest(args.league, args.providers)


if __name__ == "__main__":
    sys.exit(main())
