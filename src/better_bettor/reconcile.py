"""Find stored events that disagree with the current registry (Sections 4, 5, 22).

    uv run python -m better_bettor.reconcile epl
    uv run python -m better_bettor.reconcile epl --quarantine

`event_key` is derived from the league, the canonical team names and the
kickoff date. All three can change *after* rows are written: a team alias is
added, a league key is corrected, a test writes a fixture-shaped row. When they
do, the stored key no longer matches the key the same fixture would be given
today, and one match starts living under two identities — which is invisible
until something reads across both and finds each half missing what the other
has.

This does not guess at which rows are wrong. For every stored event it rebuilds
the key from the stored team names through the *current* alias map and compares.
A key that rebuilds to itself is consistent; one that rebuilds to something else
is superseded, and the something else is named.

Report-only by default. `--quarantine` writes every affected row to a JSON file
first and only then deletes, so an operation that Section 22 would otherwise
make irreversible stays recoverable — the append-only trigger exists to stop
accidents, and stepping around it deliberately still has to leave evidence.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.models import build_event_key
from better_bettor.registry import load_registry
from better_bettor.storage import db

QUARANTINE_DIR = Path("quarantine")


@dataclass(frozen=True)
class Superseded:
    """One stored event whose key no longer matches what it would be given."""

    event_key: str
    rebuilt_key: str
    home_team: str
    away_team: str
    commence_time: datetime
    quotes: int
    last_quote: datetime | None
    reason: str
    # True when this key received a quote in the newest ingestion tick. A
    # superseded key that is STILL being written means the split is happening
    # now and is a code bug; one that stopped is residue from before the
    # registry was corrected. Very different problems, never one count.
    #
    # Measured against the newest quote in the store rather than against the
    # wall clock. "Written in the last 24 hours" called yesterday's test rows a
    # live split simply because the session was still inside the window; "wrote
    # in the same tick as the most recent real one" cannot.
    is_live: bool = False


def rebuild_key(league_key: str, home_team: str, away_team: str, commence, registry) -> str:
    """The key this fixture would be given today, from the stored names."""
    league = registry.league(league_key)
    return build_event_key(
        league_key, league.canonical_team(home_team), league.canonical_team(away_team),
        commence,
    )


def find_superseded(conn, league_key: str, registry=None) -> list[Superseded]:
    """Every stored event for a league whose key no longer rebuilds to itself.

    Rows whose league_key is not the canonical one are caught too: they cannot
    even be looked up in the registry, which is itself the finding.
    """
    registry = registry or load_registry()
    with conn.cursor() as cur:
        cur.execute("SELECT max(observed_at) FROM odds_quotes")
        latest_tick = cur.fetchone()[0]
        cur.execute(
            """
            SELECT e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time,
                   count(q.*) AS quotes, max(q.observed_at) AS last_quote
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE (e.league_key = %s OR e.event_key LIKE %s)
              -- Synthetic rows are reported separately by find_synthetic. Left
              -- in here they would appear twice and, being recent, would raise
              -- a live-split alarm for something no provider ever wrote.
              AND e.event_key NOT LIKE 'ek-%%'
              AND e.event_key <> 'e1'
              AND e.event_key !~ 'hullcity[0-9a-f]{12}' 
            GROUP BY e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time
            ORDER BY e.commence_time
            """,
            (league_key, f"%{league_key}%"),
        )
        rows = cur.fetchall()

    found: list[Superseded] = []
    for key, stored_league, home, away, commence, quotes, last_quote in rows:
        try:
            rebuilt = rebuild_key(league_key, home, away, commence, registry)
            reason = "team alias resolves to a different canonical name"
        except Exception:  # noqa: BLE001 - an unregistered league IS the finding
            rebuilt, reason = "<unknown league>", f"league {stored_league!r} not registered"
        if stored_league != league_key:
            reason = f"stored under league {stored_league!r}, not {league_key!r}"
        elif key == rebuilt:
            continue
        found.append(
            Superseded(
                key, rebuilt, home, away, commence, quotes, last_quote, reason,
                is_live=_in_latest_tick(last_quote, latest_tick),
            )
        )
    return found


def _in_latest_tick(last_quote, latest_tick, *, window_minutes: int = 60) -> bool:
    """Did this key get a quote in the same ingestion pass as the newest quote
    in the whole store? An hour is wider than a pass and narrower than a day."""
    if last_quote is None or latest_tick is None:
        return False
    return (latest_tick - last_quote).total_seconds() <= window_minutes * 60


def find_synthetic(conn) -> list[Superseded]:
    """Rows written by benchmarks and by tests before they were isolated.

    Matched on the markers those runs actually left — a `bench` provider, and
    event keys shaped like the test fixtures' — rather than on anything that
    could also describe a real observation. A rule that could catch a genuine
    price does not belong in a delete path.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time,
                   count(q.*), max(q.observed_at)
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE e.event_key LIKE 'ek-%' OR e.event_key = 'e1'
               OR e.event_key ~ 'hullcity[0-9a-f]{12}'
            GROUP BY e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time
            """
        )
        rows = cur.fetchall()
        cur.execute("SELECT count(*) FROM odds_quotes WHERE provider = 'bench'")
        bench = int(cur.fetchone()[0])

    found = [
        Superseded(k, "<synthetic>", h, a, c, q, last, "written by a test or benchmark")
        for k, _lg, h, a, c, q, last in rows
    ]
    if bench:
        found.append(
            Superseded(
                "<provider=bench>", "<synthetic>", "", "", datetime.now(UTC), bench, None,
                "insert-benchmark rows, identified by provider rather than event",
            )
        )
    return found


def quarantine(conn, rows: list[Superseded], *, directory: Path = QUARANTINE_DIR) -> Path:
    """Archive every affected row to JSON, then delete it.

    The archive is written and flushed BEFORE anything is deleted. If the write
    fails there is nothing to recover from, because nothing has been removed
    yet — the ordering is the safety property, not the file format.

    Deleting from odds_quotes means dropping the append-only trigger for the
    duration. That is exactly the operation Section 22 wants to be impossible by
    accident, so it is done explicitly, in one transaction, only for the listed
    keys, and recorded in the validation log afterwards.
    """
    directory.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"quarantine-{stamp}.json"

    keys = [row.event_key for row in rows if not row.event_key.startswith("<")]
    drop_bench = any(row.event_key == "<provider=bench>" for row in rows)

    with conn.cursor() as cur:
        payload = {"quarantined_at": stamp, "events": [], "quotes": []}
        if keys:
            cur.execute("SELECT to_jsonb(e) FROM events e WHERE event_key = ANY(%s)", (keys,))
            payload["events"] = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT to_jsonb(q) FROM odds_quotes q WHERE event_key = ANY(%s)", (keys,)
            )
            payload["quotes"] = [r[0] for r in cur.fetchall()]
        if drop_bench:
            cur.execute("SELECT to_jsonb(q) FROM odds_quotes q WHERE provider = 'bench'")
            payload["quotes"].extend(r[0] for r in cur.fetchall())

        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

        cur.execute("ALTER TABLE odds_quotes DISABLE TRIGGER odds_quotes_append_only")
        try:
            if keys:
                cur.execute("DELETE FROM odds_quotes WHERE event_key = ANY(%s)", (keys,))
            if drop_bench:
                cur.execute("DELETE FROM odds_quotes WHERE provider = 'bench'")
        finally:
            # Re-armed even if the delete failed. Leaving the audit trail
            # writable because an error happened is the one outcome that must
            # not be possible.
            cur.execute("ALTER TABLE odds_quotes ENABLE TRIGGER odds_quotes_append_only")
        if keys:
            cur.execute("DELETE FROM event_provider_ids WHERE event_key = ANY(%s)", (keys,))
            cur.execute("DELETE FROM events WHERE event_key = ANY(%s)", (keys,))

        cur.execute(
            """
            INSERT INTO data_validation_log (provider, reason, observed, detail)
            VALUES ('reconcile', 'superseded_event_key', %s, %s)
            """,
            (
                json.dumps([r.event_key for r in rows]),
                (
                    f"quarantined {len(payload['events'])} event(s) and "
                    f"{len(payload['quotes'])} quote(s) to {path}"
                ),
            ),
        )
    conn.commit()
    return path


def render(league_key: str, superseded: list[Superseded], synthetic: list[Superseded]) -> str:
    lines = [f"Registry reconciliation — {league_key}", ""]
    live = [row for row in superseded if row.is_live]
    stale = [row for row in superseded if not row.is_live]

    if live:
        lines += [
            f"  {len(live)} key(s) STILL RECEIVING QUOTES do not match the registry.",
            (
                "  This is a live split, not residue — the ingestion path is "
                "writing a key the registry would not build:"
            ),
        ]
        lines += [f"    {row.event_key}  ->  {row.rebuilt_key}  ({row.reason})" for row in live]
        lines.append("")

    if stale:
        lines += [
            (
                f"  {len(stale)} superseded key(s), no longer written to. "
                "Residue from before the registry was corrected:"
            ),
        ]
        for row in stale:
            last = f"last quote {row.last_quote:%Y-%m-%d}" if row.last_quote else "no quotes"
            lines.append(
                f"    {row.event_key}  ->  {row.rebuilt_key}"
                f"  ({row.quotes} quotes, {last})"
            )
        lines.append("")

    if synthetic:
        total = sum(row.quotes for row in synthetic)
        lines += [
            (
                f"  {len(synthetic)} synthetic row group(s) from tests and "
                f"benchmarks, {total} quote(s) total:"
            ),
        ]
        lines += [f"    {row.event_key}  ({row.quotes} quotes)" for row in synthetic[:8]]
        if len(synthetic) > 8:
            lines.append(f"    ... and {len(synthetic) - 8} more")
        lines.append("")

    if not superseded and not synthetic:
        lines.append("  every stored event rebuilds to its own key. Nothing to reconcile.")
    else:
        lines.append("  --quarantine archives all of the above to JSON, then deletes it.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="Find stored events that disagree with the current registry."
    )
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "--quarantine", action="store_true",
        help="archive the affected rows to JSON and then delete them",
    )
    parser.add_argument(
        "--include-synthetic", action="store_true", default=True,
        help="also report test/benchmark rows (on by default)",
    )
    args = parser.parse_args(argv)

    with db.connect() as conn:
        superseded = find_superseded(conn, args.league)
        synthetic = find_synthetic(conn) if args.include_synthetic else []
        print(render(args.league, superseded, synthetic))

        if args.quarantine:
            live = [row for row in superseded if row.is_live]
            if live:
                # Deleting the symptom of a bug that is still writing would
                # remove the evidence and change nothing.
                print(
                    f"\nREFUSED: {len(live)} key(s) are still receiving quotes. Fix the "
                    "ingestion path first — quarantining a live split deletes the "
                    "evidence and the split comes straight back."
                )
                return 1
            path = quarantine(conn, superseded + synthetic)
            print(f"\nquarantined to {path}, then deleted. Recoverable from that file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
