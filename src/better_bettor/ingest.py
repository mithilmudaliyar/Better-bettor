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
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.canonical import is_modelled_selection
from better_bettor.features import MAX_PLAUSIBLE_OVERROUND
from better_bettor.models import OddsQuote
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


# Storing a normalized row for every market a provider ships costs 5x what
# storing the consumed ones does, and buys a `catalog` report. Measured
# 2026-08-28: 76% of `odds_quotes` is markets with no MarketDefinition and a
# further 5% is a modelled market at a line we do not model - ~30,000 rows a
# tick against ~5,700 that anything reads, which is 570 MB a month against
# 105. On a laptop that is free; on a 500 MB hosted tier it is the whole
# budget inside a month.
#
# Off by default, so nothing changes for the machine that has the disk and
# wants the catalog. The hosted deployment sets it. `raw_payloads` keeps the
# provider's original response either way, so the observation is never lost -
# only its normalized copy.
STORE_UNMODELLED_ENV = "BB_STORE_UNMODELLED"


def store_unmodelled_quotes() -> bool:
    return os.environ.get(STORE_UNMODELLED_ENV, "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def consumed_quotes(quotes: list[OddsQuote]) -> list[OddsQuote]:
    """The quotes a model, prediction or settlement will ever read.

    The same question `board_from_rows` and Section 4's outlier gate ask, at
    the one place that decides what is durable. The LINE is part of it: Over
    2.5 is modelled and Over 3.5 is a different market.
    """
    return [q for q in quotes if is_modelled_selection(q.market_key, q.point)]


def _incoherent_books(quotes: list[OddsQuote]) -> set[tuple[str, str, str]]:
    """(event, market, book) triples whose own prices are not one market.

    The same rule `features._fair_probabilities` applies before de-vigging, at
    the one other place that has to answer "is this a price we can read": an
    exchange quotes best-available, so an unmatched selection sits at the far
    end of the ladder and the numbers stop being a book. Section 4's outlier
    gate was comparing those against their own previous ladder top and
    reporting 318% "price moves".

    Only meaningful once the caller has narrowed to modelled markets, where
    the outcome count is known - a 20-outcome correct-score market overrounds
    far past this bound legitimately.

    An incomplete book sums LOW and is kept, which is the safe direction: this
    excludes prices we cannot read, and must not exclude ones we simply have
    not seen all of.
    """
    prices: dict[tuple[str, str, str, float | None], list[float]] = defaultdict(list)
    for quote in quotes:
        key = (quote.event_key, quote.market_key, quote.bookmaker_key, quote.point)
        prices[key].append(quote.decimal_odds)
    return {
        key[:3]
        for key, book in prices.items()
        if sum(1.0 / price for price in book) > MAX_PLAUSIBLE_OVERROUND
    }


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
        # What the PARSER threw away, which `validate_*` never sees: a fixture
        # with an unparseable kickoff never becomes an Event to be validated.
        # Reported here because a counter with no reader is a guard nobody has,
        # and the failure it exists for looks exactly like a quiet day.
        for reason, count in sorted(source.last_skipped.items()):
            print(f"   parser skipped {count} record(s): {reason}")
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
            storable = qt.accepted
            if not store_unmodelled_quotes():
                storable = consumed_quotes(qt.accepted)
                dropped = len(qt.accepted) - len(storable)
                if dropped:
                    # Said out loud, never silent. A store that quietly keeps
                    # less than it is asked to is indistinguishable from a
                    # provider that sent less.
                    print(
                        f"   {dropped} quote(s) not stored: no model consumes them "
                        f"({STORE_UNMODELLED_ENV}=0). The raw payload keeps them."
                    )
            written = db.insert_quotes(conn, storable)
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
            incoherent = _incoherent_books(qt.accepted)
            for event_key, market, outcome, book, point, previous, current in (
                db.consecutive_price_changes(
                    conn, source.provider, league_key, since=started
                )
            ):
                # Scoped to what this pipeline actually consumes, because of
                # the 204 rows the gate logged in its whole life, at most 7
                # are on a modelled market from a book whose prices are
                # readable. 94 are the two exchanges (43 betfair h2h, 41
                # betfair h2h_lay, 10 smarkets), whose h2h prices
                # `_fair_probabilities` already refuses; 103 are cloudbet
                # micro-markets with no MarketDefinition - goalscorer,
                # correct score, team totals, corner and booking lines. A log
                # whose every line is familiar is a log nobody reads, and
                # this one grew by ~100 rows a tick.
                #
                # "At most 7" and not "7": the remainder are cloudbet
                # `soccer.total_goals`, and the log records the market but
                # not the LINE, so it cannot say which of them were Over/Under
                # 2.5 and which were 4.5. That is the same defect one level
                # down, and it is why the line is in `detail` below.
                #
                # A third clause is upstream, in the SQL: pre-match only.
                # 71 of the 94 flags that survived the two below, measured
                # over a week of stored quotes, were on fixtures that had
                # already kicked off - an in-play price collapsing to 1.01 is
                # the match happening, not an anomaly.
                #
                # Both clauses here are needed. The 5pp bar was calibrated on "52
                # of 52 flags on markets this system models" - and h2h_lay is
                # not a modelled market, so 41 of those 52 were the exchange
                # lay ladder, where an empty book is not a price that moved.
                # Dropping only the micro-markets would leave exactly the
                # rows the calibration got wrong, looking cleaned.
                if not is_modelled_selection(market, point):
                    continue
                if (event_key, market, book) in incoherent:
                    continue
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
                        # The line is part of the selection's identity, and
                        # a log that omits it cannot answer which market it
                        # flagged - which is exactly what the 204 rows above
                        # could not be sorted by.
                        detail=(
                            f"{market}/{outcome}"
                            + ("" if point is None else f"@{point:g}")
                            + f" at {book}: {issue.detail}"
                        ),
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
