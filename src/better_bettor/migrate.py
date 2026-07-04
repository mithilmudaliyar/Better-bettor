"""Move the store to a hosted Postgres, so the loop can leave the laptop.

    uv run python -m better_bettor.migrate            # plan only, writes nothing
    uv run python -m better_bettor.migrate --apply    # do it

Source is `DATABASE_URL`, target is `SUPABASE_URL` (both from `.env`; the
target name is a flag). Two variables rather than one on purpose: the laptop
loop keeps running against the source for the whole migration, and cutover is
a separate, later, reversible act. A migration that repoints the live loop as
its first step has no way back.

**What this deliberately does NOT copy: the archive.** `historical_odds` is
680 MB and `match_results` 53 MB, and both are a free re-download from
football-data.co.uk. Shipping 733 MB over the wire to save a `backfill` run is
the expensive way to do a cheap thing, and the backfill writes straight into
the target. The plan prints the exact command.

**What it does copy is under two megabytes** - predictions, settlements,
phases, bankroll, model versions, the overfit log and the events they hang
off. That is the entire irreplaceable surface of this project: everything
else is either re-fetchable or re-accumulates.

Idempotent. Every copy lands through a staging table and inserts with
ON CONFLICT DO NOTHING, so a half-finished run is fixed by running it again -
which matters because the one thing worse than a slow migration is one that
cannot be resumed after a dropped connection.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from better_bettor.canonical import MARKET_ALIASES
from better_bettor.storage import db

# Quotes for markets nothing consumes are 76% of `odds_quotes` by row count,
# and another 5% are modelled markets at a line we do not model. Measured
# 2026-08-28: 449,235 of 591,196 rows, against ~114,000 the pipeline ever
# reads. They are not copied - `raw_payloads` still holds the provider's
# original response, so nothing about what was quoted is lost.
#
# DERIVED from the alias table, never listed here. The first version of this
# constant was hand-copied and was already wrong: it omitted `ML` and
# `Totals`, odds-api.io's spellings. That connector is dropped from
# `odds_providers` today and is one registry line from returning, at which
# point a hand-maintained copy would have silently dropped every quote it
# produced. A fact written in one file is not enforced in another - and this
# file learned it the same day it wrote the rule down.
CONSUMED_MARKETS = tuple(sorted(MARKET_ALIASES))

# The live board `predict` reads is hours old at most, and CLV is measured on
# the archive rather than on these. Older rows are history nothing queries.
QUOTE_RETENTION_DAYS = 30


@dataclass(frozen=True)
class Copy:
    """One table, and the slice of it worth moving."""

    table: str
    why: str
    #: Extra SQL predicate. None copies the table whole.
    where: str | None = None

    def select(self) -> str:
        return f"SELECT * FROM {self.table}" + (
            f" WHERE {self.where}" if self.where else ""
        )

    def count(self) -> str:
        return f"SELECT count(*) FROM {self.table}" + (
            f" WHERE {self.where}" if self.where else ""
        )


# Order matters exactly once: `event_provider_ids` references `events`. It is
# the only foreign key in the schema, checked rather than assumed.
PLAN: tuple[Copy, ...] = (
    Copy("events", "fixtures every other table hangs off"),
    Copy("event_provider_ids", "each provider's own id for a fixture"),
    Copy("market_phase", "which markets are in Phase A, and since when"),
    Copy("predictions", "THE irreplaceable table - every Phase A observation"),
    Copy("settlements", "what those predictions turned into"),
    Copy("bankroll_events", "the paper ledger, one continuous run per market"),
    Copy("model_versions", "Section 10's champion decisions"),
    Copy("overfit_suspects", "and its refusals, which are the audit trail"),
    Copy("autopilot_log", "every toggle flip, with the reason a human gave"),
    Copy(
        "data_validation_log",
        "Section 4's suspect log",
        where="logged_at > now() - interval '90 days'",
    ),
    Copy(
        "ingestion_runs",
        "the heartbeat the watchdog reads - recent only, it is a clock",
        where="started_at > now() - interval '30 days'",
    ),
    Copy(
        "odds_quotes",
        "live prices for markets the pipeline actually consumes",
        where=(
            "market_key IN ("
            + ", ".join(f"'{m}'" for m in CONSUMED_MARKETS)
            + f") AND observed_at > now() - interval '{QUOTE_RETENTION_DAYS} days'"
        ),
    ),
)

# Printed, not run: a free re-download beats 733 MB over the wire.
BACKFILL_SEASONS = ("1920", "2021", "2122", "2223", "2324", "2425", "2526", "2627")


def target_dsn(env_name: str) -> str:
    dsn = os.environ.get(env_name)
    if not dsn:
        raise SystemExit(
            f"{env_name} is not set. Put the Supabase SESSION POOLER URI in .env as\n"
            f"  {env_name}=postgresql://...@...pooler.supabase.com:5432/postgres\n"
            "The session pooler, not the transaction pooler: psycopg promotes a\n"
            "repeated query to a prepared statement and transaction-mode pooling\n"
            "cannot carry those across connections."
        )
    return db.reject_transaction_pooler(dsn, var=env_name)


def redacted(dsn: str) -> str:
    """A DSN safe to print.

    The password is the only part worth hiding, and a migration that prints it
    into a terminal scrollback has leaked it into somewhere nobody will think
    to clear.
    """
    from psycopg.conninfo import conninfo_to_dict

    info = conninfo_to_dict(dsn)
    return f"{info.get('host', '?')}:{info.get('port', '?')}/{info.get('dbname', '?')}"


def apply_schema(target: psycopg.Connection) -> None:
    """Idempotent by construction - every statement is IF NOT EXISTS or OR
    REPLACE, and `maybe_hypertable` no-ops where TimescaleDB is absent."""
    schema = (Path(db.__file__).parent / "schema.sql").read_text(encoding="utf-8")
    target.execute(schema)
    target.commit()


def _columns(conn: psycopg.Connection, table: str) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s "
            "ORDER BY ordinal_position",
            (table,),
        )
        return [row[0] for row in cur.fetchall()]


def shared_columns(
    source: psycopg.Connection, target: psycopg.Connection, table: str
) -> tuple[list[str], list[str]]:
    """Columns both sides have, in the TARGET's order, and what was dropped.

    Never `SELECT *`. Binary COPY is POSITIONAL, and the two databases do not
    agree on position: this store grew `predictions.insufficient_history` by
    ALTER TABLE, which appends, while a database built fresh from schema.sql
    gets it from CREATE TABLE, in the middle. The first rehearsal of this
    migration failed on exactly that - `incorrect binary data format ...
    column insufficient_history` - and it failed loudly only because the types
    happened to disagree. Two TEXT columns swapped would have copied silently
    into the wrong fields.

    A column missing on one side is returned rather than skipped quietly. A
    migration that drops a column without saying so is the same failure this
    project keeps cataloguing, on data that cannot be re-derived.
    """
    src_cols = _columns(source, table)
    tgt_cols = _columns(target, table)
    shared = [c for c in tgt_cols if c in src_cols]
    dropped = [c for c in src_cols if c not in tgt_cols]
    return shared, dropped


def copy_table(
    source: psycopg.Connection, target: psycopg.Connection, plan: Copy
) -> tuple[int, list[str]]:
    """Stream one table's slice across, skipping rows the target already has.

    Through a staging table rather than straight into the real one, because
    COPY has no ON CONFLICT. Without that, a re-run after a dropped connection
    fails on the first duplicate key and the migration is not resumable -
    which is the state you least want to be in halfway through one.
    """
    columns, dropped = shared_columns(source, target, plan.table)
    if not columns:
        raise SystemExit(f"{plan.table}: source and target share no columns")
    projection = ", ".join(f'"{c}"' for c in columns)

    with source.cursor() as src, target.cursor() as dst:
        dst.execute(
            f"CREATE TEMP TABLE _staging (LIKE {plan.table} INCLUDING DEFAULTS) "
            "ON COMMIT DROP"
        )
        select = plan.select().replace("SELECT *", f"SELECT {projection}", 1)
        with src.copy(f"COPY ({select}) TO STDOUT (FORMAT BINARY)") as out, dst.copy(
            f"COPY _staging ({projection}) FROM STDIN (FORMAT BINARY)"
        ) as into:
            for chunk in out:
                into.write(chunk)
        dst.execute(
            f"INSERT INTO {plan.table} ({projection}) "
            f"SELECT {projection} FROM _staging ON CONFLICT DO NOTHING"
        )
        written = dst.rowcount
    target.commit()
    return written, dropped


def source_counts(source: psycopg.Connection) -> dict[str, int]:
    counts = {}
    for plan in PLAN:
        with source.cursor() as cur:
            cur.execute(plan.count())
            counts[plan.table] = cur.fetchone()[0]
    return counts


def render_plan(counts: dict[str, int], *, target_env: str) -> str:
    width = max(len(p.table) for p in PLAN)
    lines = [
        f"  {p.table:<{width}}  {counts[p.table]:>8,}  {p.why}" for p in PLAN
    ]
    lines.append(f"  {'':<{width}}  {sum(counts.values()):>8,}  rows to move")
    lines += [
        "",
        "  NOT copied, by design:",
        "    historical_odds / match_results - 733 MB, and a free re-download.",
        "    Run this against the target once the schema is applied:",
        f"      DATABASE_URL=${target_env} uv run python -m better_bettor.backfill "
        "<league> " + " ".join(BACKFILL_SEASONS),
        "    raw_payloads - reconstruction material, not needed to resume.",
    ]
    return "\n".join(lines)


NEXT_STEPS = """
Done. Next, in this order:
  1. backfill the archive into the target (command above)
  2. add the GitHub Actions secrets - see docs/HOSTING.md
  3. run the workflow manually and prove it end to end
  4. ONLY THEN stop the laptop loop

Proving 3 before 4 is the whole point: a cutover that stops the old loop first
cannot report its own failure - the heartbeat is a row in the database that is
down.
"""


def run(*, target_env: str, apply: bool) -> int:
    source = db.connection_string()
    target = target_dsn(target_env)
    if source == target:
        raise SystemExit("source and target are the same database; nothing to do")

    print(f"source  {redacted(source)}")
    print(f"target  {redacted(target)}")
    print(
        "mode    "
        + ("APPLY - writing to the target" if apply else "PLAN ONLY - nothing is written")
        + "\n"
    )

    with psycopg.connect(source, connect_timeout=10) as src:
        counts = source_counts(src)
    print(render_plan(counts, target_env=target_env) + "\n")

    if not apply:
        print("Plan only. Re-run with --apply to write.")
        return 0

    width = max(len(p.table) for p in PLAN)
    with (
        psycopg.connect(source, connect_timeout=10) as src,
        psycopg.connect(target, connect_timeout=30) as dst,
    ):
        print("applying schema...", flush=True)
        apply_schema(dst)
        for plan in PLAN:
            if counts[plan.table] == 0:
                print(f"  {plan.table:<{width}}  nothing to copy")
                continue
            written, dropped = copy_table(src, dst, plan)
            skipped = counts[plan.table] - written
            note = f" ({skipped:,} already there)" if skipped else ""
            print(f"  {plan.table:<{width}}  {written:>8,} copied{note}", flush=True)
            if dropped:
                # Named, never silent. A column the target does not have is a
                # schema the target does not have, and on `predictions` that
                # would be data nothing can re-derive.
                print(
                    f"  {'':<{width}}  WARNING: source column(s) the target lacks, "
                    f"NOT copied: {', '.join(dropped)}"
                )

    print(NEXT_STEPS)
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Move the store to a hosted Postgres.")
    parser.add_argument(
        "--target-env",
        default="SUPABASE_URL",
        help="env var holding the target DSN (default: SUPABASE_URL)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually write; without it this prints the plan and stops",
    )
    args = parser.parse_args(argv)
    return run(target_env=args.target_env, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
