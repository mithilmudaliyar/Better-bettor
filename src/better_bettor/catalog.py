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

  MODELLED            translated, and the model factory has a definition
  TRANSLATED          translated, no definition yet - work, not a blocker
  NO_HISTORY          translated, and the archive has never carried it, so it
                      cannot be walk-forward validated at all
  ARCHIVE_UNKNOWN     the league has no archive rows at all, so nothing is known
                      about any one market in it
  UNTRANSLATED        the provider's name for it means nothing to us yet

UNTRANSLATED is deliberately not merged into NO_HISTORY. One says the archive
lacks the past; the other says we have not read the present. The first is a data
problem nobody here can fix, the second is a line in `canonical.MARKET_ALIASES`.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.canonical import MARKET_ALIASES
from better_bettor.features import MARKETS
from better_bettor.registry import load_registry

DEFAULT_WINDOW_HOURS = 6


class Support(Enum):
    MODELLED = "modelled"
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
    canonical_key: str | None
    archive_rows: int
    support: Support

    @property
    def blocker(self) -> str:
        return {
            Support.MODELLED: "none - this market is in the pipeline",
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
    live_counts: dict[str, int], archive_counts: dict[str, int]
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

    out: list[MarketSupport] = []
    for provider_key, quotes in live_counts.items():
        canonical_key = MARKET_ALIASES.get(provider_key)
        if canonical_key is None:
            out.append(
                MarketSupport(provider_key, quotes, None, 0, Support.UNTRANSLATED)
            )
            continue
        archive_rows = archive_counts.get(canonical_key, 0)
        if canonical_key in MARKETS:
            support = Support.MODELLED
        elif archive_rows > 0:
            support = Support.TRANSLATED
        elif archive_known:
            support = Support.NO_HISTORY
        else:
            support = Support.ARCHIVE_UNKNOWN
        out.append(
            MarketSupport(provider_key, quotes, canonical_key, archive_rows, support)
        )
    return sorted(out, key=lambda m: (-m.quotes, m.provider_key))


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


def live_market_counts(conn, league_key: str, *, hours: int) -> dict[str, int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT q.market_key, count(*)
            FROM odds_quotes q
            JOIN events e ON e.event_key = q.event_key
            WHERE e.league_key = %s
              AND q.observed_at > now() - make_interval(hours => %s)
            GROUP BY 1
            """,
            (league_key, hours),
        )
        return dict(cur.fetchall())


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
        f"  {len(supports)} distinct market(s) quoted, of which:",
    ]
    lines += [
        f"    {counts[state]:>3}  {state.value}" for state in Support if counts[state]
    ]
    lines += [
        "",
        "  Quoted is not modellable. Section 8 allows walk-forward validation",
        "  only, so a market with a live price and no past can be watched and",
        "  not modelled.",
        "",
        f"  {'provider market':<52}{'quotes':>8}  {'state':<24}",
    ]
    for market in supports[:limit]:
        lines.append(
            f"  {market.provider_key[:52]:<52}{market.quotes:>8}  "
            f"{market.support.value:<24}"
        )
    if len(supports) > limit:
        # Named rather than dropped: "and 42 more" is a different report from a
        # list of 15 that looks complete.
        lines.append(f"  ... and {len(supports) - limit} more, all quoted less often")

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
        live = live_market_counts(conn, args.league, hours=args.hours)
        archive = archive_market_counts(conn, args.league)

    print(
        render(
            args.league,
            classify(live, archive),
            archive_only(archive, live),
            hours=args.hours,
            limit=args.limit,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
