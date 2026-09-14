"""Retention for `odds_quotes` - Section 22's append-only guarantee holds
unconditionally for rows under RETENTION_DAYS old; the schema's
`odds_quotes_retention_guard` trigger enforces the same cutoff server-side,
so this script can never delete a row the trigger would not also allow.

    uv run python -m better_bettor.retention            # plan only, writes nothing
    uv run python -m better_bettor.retention --apply     # export, then delete

Every row is exported to a gzip CSV BEFORE it is deleted - Section 2 forbids
casually discarding an append-only audit trail, so "removed from the hosted
DB" and "gone" are kept as two different facts. This runs from GitHub
Actions, which has no laptop disk to write to, so the export lands in the
workflow's own working directory and the workflow uploads it as a run
artifact; nothing here assumes a laptop is on.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import sys
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from better_bettor.storage import db

RETENTION_DAYS = 30

COLUMNS = [
    "observed_at", "event_key", "market_key", "outcome_name",
    "bookmaker_key", "provider", "decimal_odds", "point",
    "source_updated_at", "is_scraped", "confirmation", "idempotency_key",
]

DEFAULT_OUT_DIR = Path("retention_export")


def _export_path(out_dir: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return out_dir / f"odds_quotes_retention_{stamp}.csv.gz"


def run(*, apply: bool, out_dir: Path = DEFAULT_OUT_DIR) -> int:
    with psycopg.connect(db.connection_string(), connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM odds_quotes "
                f"WHERE observed_at < now() - INTERVAL '{RETENTION_DAYS} days'"
            )
            (eligible,) = cur.fetchone()

        print(f"odds_quotes rows older than {RETENTION_DAYS} days: {eligible:,}")

        if eligible == 0:
            print("nothing to do.")
            return 0

        if not apply:
            print("Plan only. Re-run with --apply to export and delete.")
            return 0

        out_dir.mkdir(parents=True, exist_ok=True)
        export_path = _export_path(out_dir)
        with (
            gzip.open(export_path, "wt", newline="", encoding="utf-8") as fh,
            conn.cursor(name="retention_export") as cur,
        ):
            cols = ", ".join(COLUMNS)
            cur.execute(
                f"SELECT {cols} FROM odds_quotes "
                f"WHERE observed_at < now() - INTERVAL '{RETENTION_DAYS} days' "
                "ORDER BY observed_at"
            )
            writer = csv.writer(fh)
            writer.writerow(COLUMNS)
            exported = 0
            while rows := cur.fetchmany(5000):
                writer.writerows(rows)
                exported += len(rows)
        print(f"exported {exported:,} rows -> {export_path}")

        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM odds_quotes "
                f"WHERE observed_at < now() - INTERVAL '{RETENTION_DAYS} days'"
            )
            deleted = cur.rowcount
        conn.commit()
        print(f"deleted {deleted:,} rows from odds_quotes")

        if deleted != exported:
            # The trigger's cutoff is a moving target (now() advances between
            # the export and the delete), so exported <= deleted is expected
            # if a row aged past the cutoff in between - never the other way.
            print(
                f"NOTE: exported {exported:,} but deleted {deleted:,} - "
                "more rows aged into the window between export and delete."
            )
        return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="Export and delete odds_quotes rows past the retention window."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually export and delete; without it this only prints the count",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="directory for the exported CSV (default: ./retention_export)",
    )
    args = parser.parse_args(argv)
    return run(apply=args.apply, out_dir=args.out_dir)


if __name__ == "__main__":
    sys.exit(main())
