"""What the market catalog actually supports, measured (Section 6, item 8).

    uv run python -m better_bettor.catalog epl
    uv run python -m better_bettor.catalog epl --hours 24

Section 23's item 8 says to expand one connected sport from headline markets to
its micro-market catalog "before assuming this scales cleanly to every sport".
This is the measurement that assumption needs, and it is a command rather than a
paragraph because the answer changes as connectors and archives change.

**The question is not what is quoted - it is what can be VALIDATED.** Section 8
allows only walk-forward validation on real history, so a market with a live
price and no past is not a market this system can model. It is a market it can
watch. Those two are easy to confuse when a board is showing fifty of them.

Every market therefore lands in one of four states, and the boundaries between
them are the point:

  MODELLED            translated, modelled, and priced by enough books to
                      actually produce a prediction
  NO_CONSENSUS        translated and modelled, but priced by fewer books than
                      `predict` needs - so it is quoted, green on every other
                      axis, and has never produced a prediction
  TRANSLATED          translated, no definition yet - work, not a blocker
  NO_HISTORY          translated, and the archive has never carried it, so it
                      cannot be walk-forward validated at all
  ARCHIVE_UNKNOWN     the league has no archive rows at all, so nothing is known
                      about any one market in it
  UNTRANSLATED        the provider's name for it means nothing to us yet

UNTRANSLATED is deliberately not merged into NO_HISTORY. One says the archive
lacks the past; the other says we have not read the present. The first is a data
problem nobody here can fix, the second is a line in `canonical.MARKET_ALIASES`.

**NO_CONSENSUS exists because this report once graded `totals` MODELLED while it
had never produced a single prediction on any league.** Every axis the report
checked was green - translated, modelled, archive history, quotes arriving. The
axis it did not check is the one `predict` enforces: how many distinct books
price the market. the-odds-api was never asked for totals, so cloudbet's single
quote was the whole market, two short of MIN_BOOKS_FOR_CONSENSUS, and every
fixture was declined silently. A market is live only when the registry, the
translator AND the fetcher all name it, and a listing keyed on what arrived
cannot see the fetcher's half - it can only see the book count that half
produces. So the book count is what this counts.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

from better_bettor import ingest
from better_bettor.canonical import MARKET_ALIASES
from better_bettor.features import MARKETS
from better_bettor.ingest import store_unmodelled_quotes
from better_bettor.predict import MIN_BOOKS_FOR_CONSENSUS
from better_bettor.registry import load_registry
from better_bettor.service import CONFIGURED_INTERVAL_SECONDS

# One cadence, not a fixed six hours. The loop ticks every 28, so a 6-hour
# window is empty for 79% of every cycle and `catalog <league>` reported "no
# quote seen in the last 6h" to anyone who ran it between ticks - which is the
# same defect `predict`'s quote-age bound had, in the reader built to diagnose
# it. This one at least says it cannot tell a silent loop from an empty board,
# which is why it read as a limitation rather than as a bug.
#
# `--hours` still overrides for a deliberately narrower or wider look. The
# number does not live in a human's memory: that is the deferral `--interval`
# already was, and the run where it is forgotten is the run that lies.
DEFAULT_WINDOW_HOURS = round(CONFIGURED_INTERVAL_SECONDS / 3600)


class Support(Enum):
    MODELLED = "modelled"
    # Green on every other axis and structurally incapable of predicting. Kept
    # separate from MODELLED because that is exactly the confusion that let
    # `totals` sit dead on nine leagues while this report called it fine.
    NO_CONSENSUS = "modelled, too few books"
    TRANSLATED = "translated, not modelled"
    NO_HISTORY = "no archive history"
    # Distinct from NO_HISTORY: this league has no archive rows at all, so
    # nothing is known either way about any one market in it.
    ARCHIVE_UNKNOWN = "archive not loaded"
    UNTRANSLATED = "not translated"


@dataclass(frozen=True)
class MarketSupport:
    """One market as the provider names it, and how far it can currently go."""

    provider_key: str
    quotes: int
    # Books pricing this market. For a TRANSLATED market that means books
    # pricing the canonical market across every provider key that maps to it,
    # because that is the population `predict` de-vigs and therefore the number
    # that decides whether the market predicts at all. Showing the per-key count
    # instead put "1 book" next to "modelled" on a healthy row - which is what
    # the defect this state exists for looked like, so the column would have
    # raised a false alarm about the exact thing it was added to detect.
    #
    # None means NOT MEASURED, and it is not 0. A caller that did not count
    # books has not discovered an unpriced market, and grading it as one would
    # be Section 4's forbidden substitution - a failure to observe collapsing
    # into an observation of nothing.
    books: int | None
    canonical_key: str | None
    archive_rows: int
    support: Support

    @property
    def blocker(self) -> str:
        return {
            Support.MODELLED: "none - this market is in the pipeline",
            Support.NO_CONSENSUS: (
                f"only {self.books} book(s) price it, against the "
                f"{MIN_BOOKS_FOR_CONSENSUS} `predict` requires. Nothing is wrong "
                "with the model or the archive - a provider is not being asked "
                "for this market, or has stopped quoting it"
            ),
            Support.TRANSLATED: (
                "no MarketDefinition. Archive history exists, so this is a "
                "model-factory entry away from being backtestable"
            ),
            Support.NO_HISTORY: (
                "the archive has never carried this market, so there is nothing "
                "to walk-forward validate against. Not fixable in code"
            ),
            Support.ARCHIVE_UNKNOWN: (
                "this league has no archive rows at all, so whether this market "
                "has history is unknown - backfill it before concluding anything"
            ),
            Support.UNTRANSLATED: (
                "no entry in canonical.MARKET_ALIASES. Whether history exists is "
                "unknown until it has a canonical name - which is a fact about "
                "us, not about the market"
            ),
        }[self.support]


def classify(
    live_counts: dict[str, int],
    archive_counts: dict[str, int],
    book_counts: dict[str, int] | None = None,
) -> list[MarketSupport]:
    """Classify every live market key, busiest first.

    `archive_counts` is keyed by CANONICAL market name, `live_counts` by the
    provider's own. Deliberately not reconciled by guessing: a provider key with
    no alias gets UNTRANSLATED and its archive column stays unknown rather than
    being matched on a name that merely looks similar. Guessing here is exactly
    what `canonical` refuses to do, and for the same reason - a wrong mapping
    prices the wrong market and nothing downstream can tell.
    """
    # An empty archive map is not evidence that no market has history - it is
    # equally consistent with the league never having been backfilled, or with
    # the query having missed. Claiming NO_HISTORY off it would turn "we did not
    # look successfully" into "the market has no past", which is the one
    # substitution Section 4 exists to prevent.
    archive_known = bool(archive_counts)
    books_known = book_counts is not None
    books_by_key = book_counts or {}

    out: list[MarketSupport] = []
    for provider_key, quotes in live_counts.items():
        canonical_key = MARKET_ALIASES.get(provider_key)
        books = books_by_key.get(provider_key, 0) if books_known else None
        if canonical_key is None:
            out.append(
                MarketSupport(provider_key, quotes, books, None, 0, Support.UNTRANSLATED)
            )
            continue
        archive_rows = archive_counts.get(canonical_key, 0)
        if books_known:
            # Summed across the canonical market, not this one provider key: two
            # providers quoting the same market under different names are two
            # sources of consensus, not one each.
            books = _canonical_books(canonical_key, live_counts, books_by_key)
        if canonical_key in MARKETS:
            support = Support.MODELLED
            if books_known and books < MIN_BOOKS_FOR_CONSENSUS:
                support = Support.NO_CONSENSUS
        elif archive_rows > 0:
            support = Support.TRANSLATED
        elif archive_known:
            support = Support.NO_HISTORY
        else:
            support = Support.ARCHIVE_UNKNOWN
        out.append(
            MarketSupport(
                provider_key, quotes, books, canonical_key, archive_rows, support
            )
        )
    return sorted(out, key=lambda m: (-m.quotes, m.provider_key))


def _canonical_books(
    canonical_key: str, live_counts: dict[str, int], books_by_key: dict[str, int]
) -> int:
    """Books pricing one canonical market, across every provider key for it.

    An upper bound, and deliberately so: it sums per-provider-key counts rather
    than de-duplicating book identities across providers, which the stored rows
    cannot do reliably (CLAUDE.md records `888Sport` and `sport888` as a
    suspected single operator under two unnormalised keys). Over-counting here
    makes the report SAY CONSENSUS slightly too readily, never too rarely - so a
    market this flags as NO_CONSENSUS really is one.
    """
    return sum(
        books_by_key.get(key, 0)
        for key in live_counts
        if MARKET_ALIASES.get(key) == canonical_key
    )


def archive_only(
    archive_counts: dict[str, int], live_counts: dict[str, int]
) -> list[tuple[str, int]]:
    """Markets the archive carries that no live key currently translates to.

    The actionable half of the report. A market with a large archive and no live
    alias is not a data problem - it is a market the system could already be
    modelling and is not, and it will never appear in the listing above to say
    so, because that listing is keyed on what the board is quoting.
    """
    reachable = {MARKET_ALIASES[key] for key in live_counts if key in MARKET_ALIASES}
    return sorted(
        ((key, rows) for key, rows in archive_counts.items() if key not in reachable),
        key=lambda pair: -pair[1],
    )


def live_market_counts(
    conn, league_key: str, *, hours: int
) -> tuple[dict[str, int], dict[str, int]]:
    """Quotes and DISTINCT BOOKS per provider market key, over the window.

    Both, from one scan, because they answer different questions and only the
    second one predicts. A market can carry thousands of quotes from a single
    book - `totals` did, on nine leagues, for as long as it has existed here -
    and quote volume looks like health right up until `predict` counts the
    books and declines.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT q.market_key, count(*), count(DISTINCT q.bookmaker_key)
            FROM odds_quotes q
            JOIN events e ON e.event_key = q.event_key
            WHERE e.league_key = %s
              AND q.observed_at > now() - make_interval(hours => %s)
            GROUP BY 1
            """,
            (league_key, hours),
        )
        rows = cur.fetchall()
    return (
        {key: quotes for key, quotes, _ in rows},
        {key: books for key, _, books in rows},
    )


def archive_market_counts(conn, league_key: str) -> dict[str, int]:
    """Archive rows per canonical market, for this league only.

    Per league, because "the archive carries Asian handicap" is not the same
    claim as "the archive carries Asian handicap for this league", and item 8 is
    a question about one sport's catalog at a time.

    **Matched on the event_key prefix, not by joining `events`.** The first
    version of this joined, and returned zero for every market - the archive is
    loaded straight into `historical_odds` and `match_results` and has no
    `events` rows at all, so the join emptied the result silently and the report
    then announced that no market had history. A wrong query and a real finding
    are indistinguishable when the answer is an empty set, which is why the
    caller is told when this comes back empty rather than left to infer it.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT market_key, count(*)
            FROM historical_odds
            WHERE event_key LIKE %s
            GROUP BY 1
            """,
            (f"{league_key}:%",),
        )
        return dict(cur.fetchall())


def _canonical_note(supports, state) -> str:
    """How many MARKETS a state's provider keys actually reach, when fewer.

    Silent when they are the same number, which is the usual case and the one
    where a parenthesis would be noise. An untranslated key has no canonical
    name by definition, so it is never annotated - "0 distinct markets" would
    be true and read as a fault.
    """
    keys = {m.canonical_key for m in supports if m.support is state and m.canonical_key}
    rows = sum(1 for m in supports if m.support is state)
    if not keys or len(keys) == rows:
        return ""
    return f"  ({len(keys)} distinct market(s): {', '.join(sorted(keys))})"


def render(
    league_key: str,
    supports: list[MarketSupport],
    unreachable: list[tuple[str, int]],
    *,
    hours: int,
    limit: int = 15,
) -> str:
    if not supports:
        return (
            f"MARKET CATALOG - {league_key}\n\n"
            f"  No quote seen in the last {hours}h. That is a silent loop or an\n"
            "  empty board, and this report cannot tell you which - run\n"
            "  `service status` for the first and `ingest` for the second."
        )

    counts = {state: 0 for state in Support}
    for market in supports:
        counts[market.support] += 1

    lines = [
        f"MARKET CATALOG - {league_key}  (quoted in the last {hours}h)",
        "",
        # "provider market key", not "market". The table has always been keyed
        # that way - the column header says so - and the summary dropped the
        # qualifier, which doubles exactly the number a reader cares about:
        # both providers ship the markets we model and only cloudbet ships the
        # long tail, so `h2h` + `soccer.match_odds/period=ft` and `totals` +
        # `soccer.total_goals/period=ft` counted 4 modelled where 2 markets
        # are modelled, while the 52 untranslated are barely inflated at all.
        # It made the ratio look twice as good as it is, and it disagreed with
        # `service`'s coverage line ("epl 2/6 modelled") on the same league
        # with no way for a reader to reconcile the two.
        f"  {len(supports)} distinct provider market key(s) quoted, of which:",
    ]
    if not store_unmodelled_quotes():
        # Otherwise this report reads "2 quoted, 0 untranslated" on a hosted
        # deployment and means "we translate everything", which is the exact
        # inversion of the truth: untranslated markets are simply not being
        # normalised here. `quoted` is a claim about the provider, and with
        # the filter on this table can only speak for what we kept.
        lines += [
            "",
            "  NOTE: this deployment does not normalise markets nothing consumes",
            f"  ({ingest.STORE_UNMODELLED_ENV}=0), so the table below is what the",
            "  pipeline KEEPS, not what the provider ships. `raw_payloads` has the",
            "  rest. Run this where the full store lives to find new markets.",
        ]
    lines += [
        f"    {counts[state]:>3}  {state.value}{_canonical_note(supports, state)}"
        for state in Support
        if counts[state]
    ]
    dead = [m for m in supports if m.support is Support.NO_CONSENSUS]
    lines += [
        "",
        "  Quoted is not modellable. Section 8 allows walk-forward validation",
        "  only, so a market with a live price and no past can be watched and",
        "  not modelled.",
        "",
    ]
    if dead:
        # Above the table, not inside it. A modelled market that cannot predict
        # is the one row nobody scans a 57-line listing to find, and it reads as
        # the healthiest thing on the board right up until you count its books.
        lines += [
            "  MODELLED AND NOT PREDICTING - too few books for a consensus:",
            "",
        ]
        lines += [
            f"    {m.canonical_key or m.provider_key:<28}"
            f"{m.books} book(s), needs {MIN_BOOKS_FOR_CONSENSUS}"
            for m in dead
        ]
        lines += [
            "",
            "  Every fixture in these markets is being declined, silently and",
            "  correctly. Check that a provider is being ASKED for the market",
            "  before looking at the model or the archive.",
            "",
        ]
    lines += [
        f"  {'provider market':<48}{'quotes':>8}{'books':>7}  {'state':<24}",
    ]
    for market in supports[:limit]:
        lines.append(
            f"  {market.provider_key[:48]:<48}{market.quotes:>8}"
            f"{'?' if market.books is None else market.books:>7}  "
            f"{market.support.value:<24}"
        )
    if len(supports) > limit:
        # Named rather than dropped: "and 42 more" is a different report from a
        # list of 15 that looks complete.
        lines.append(f"  ... and {len(supports) - limit} more, all quoted less often")
    if any(m.canonical_key for m in supports[:limit]):
        # The column is two different populations and the header cannot say so
        # on its own. On a TRANSLATED row it counts the canonical market across
        # every provider key that maps to it - deliberately, see
        # `_canonical_books` - so `soccer.total_goals/period=ft` reads 6 where
        # cloudbet alone quotes 1, the other 5 arriving under `totals` from
        # the-odds-api. On an untranslated row there is no canonical market, so
        # it is that key's own count. Two numbers under one heading is the
        # shape this project keeps finding; stating it is the cheap half.
        lines += [
            "",
            "  books: on a translated row, the CANONICAL market's books across",
            "  every provider key mapping to it - the population `predict`",
            "  de-vigs. On an untranslated row, that key's own.",
        ]

    lines += ["", "  Archive markets no live key translates to:", ""]
    if not unreachable:
        lines.append("    none - every market with history is reachable live")
    else:
        lines += [
            f"    {key:<24}{rows:>10} archive row(s) - modellable today, and not"
            for key, rows in unreachable
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="What the live market catalog can actually support."
    )
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "--hours", type=int, default=DEFAULT_WINDOW_HOURS, help="live quote window"
    )
    parser.add_argument("--limit", type=int, default=15, help="rows to list")
    args = parser.parse_args(argv)

    registry = load_registry()
    if args.league not in registry.leagues:
        print(f"unregistered league: {args.league}")
        return 1

    from better_bettor.storage import db

    with db.connect() as conn:
        live, books = live_market_counts(conn, args.league, hours=args.hours)
        archive = archive_market_counts(conn, args.league)

    print(
        render(
            args.league,
            classify(live, archive, books),
            archive_only(archive, live),
            hours=args.hours,
            limit=args.limit,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
