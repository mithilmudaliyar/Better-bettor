"""The Section 18 dashboard, as a terminal report.

Section 18 opens with the requirement everything else here serves: **win rate
and profitability must be visually distinct, because they disagree.** They are
two panels with two denominators and no shared row, and the unit-P&L panel
carries Section 18's worked example in its own help text so the two can never be
read as versions of one number.

This module *composes*. Every panel is an existing module's own renderer -
`status`, `buckets`, `risk`, `gate`, `clv`, `confidence`, `explain` - because a
dashboard that recomputed ROI its own way would eventually disagree with the
gate that promotes on it, and then the interesting question would be which one
was lying. The only genuinely new logic here is the cross-sport / cross-market
leaderboard, which is a roll-up of the same per-market numbers rather than a
different metric.

**Two panels report that they cannot be shown, and that is deliberate.** The
Section 17 behavioural panel is blocked - no connected provider exposes betting
splits - and it says so rather than rendering plausible placeholder patterns.
The same rule covers any market whose CLV is unmeasurable. Section 4's governing
rule is a display requirement too: a failure to observe must never render as an
observation of nothing.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor import buckets, confidence, gate, reconcile, risk, service, status
from better_bettor.odds import probability_points
from better_bettor.paper import Result, calibration_bins, staked_wagers
from better_bettor.registry import Registry, load_registry

# Section 18's worked example, verbatim in the help text so the unit panel can
# never be mistaken for the hit-rate panel.
UNIT_PNL_HELP = (
    "Unit P&L is stake x (decimal odds - 1) on a win and -stake on a loss - NOT "
    "the win/loss count.\n"
    "  Worked example: 10 wins at 3.00 and 10 losses, flat 1-unit stakes.\n"
    "  Wins return 10 x (3.00 - 1) = +20 units. Losses cost 10 x 1 = -10 units.\n"
    "  Net +10 units on a 50% hit rate. A high hit rate at short prices and a\n"
    "  low hit rate at long prices can both show here, and be compared."
)

# Section 17. Stated as blocked rather than rendered with placeholder data.
BEHAVIOURAL_BLOCKED = (
    "Blocked: no connected provider exposes betting splits (bet-count % vs\n"
    "money % per side). Cloudbet, the-odds-api and odds-api.io were all\n"
    "checked. Section 17 requires this flagged as pending rather than faked,\n"
    "so there is no panel here - not an empty one."
)


# --------------------------------------------------------------------------
# The leaderboard (Section 18, rolled up from Section 12's per-market numbers)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Standing:
    """One row of the leaderboard: hit rate and unit ROI, kept apart.

    Both are None-able and for different reasons. `hit_rate` is None when
    nothing has been decided; `roi` is None when nothing carried a stake. A
    Phase A market has the first and not the second, and printing 0% return for
    it would be a fabricated number rather than an absent one.
    """

    key: str
    bets: int
    wins: int
    losses: int
    voids: int
    staked_bets: int
    units_staked: float
    units_net: float

    @property
    def hit_rate(self) -> float | None:
        decided = self.wins + self.losses
        return self.wins / decided if decided else None

    @property
    def roi(self) -> float | None:
        return self.units_net / self.units_staked if self.units_staked > 0 else None


def _standing(key: str, rows: list[dict]) -> Standing:
    """Counts over OBSERVATIONS, money over rows - the same split as `status`.

    `predict` re-logs an outcome whenever its price moves, so the settled log
    holds several rows per outcome and the count is a function of how often the
    loop ticked. Counting rows here put **40.0% (8 of 20)** in the hit-rate
    panel while `status` reported **33.3% (2 of 6)** for the same market on the
    same screen - two numbers for one metric, which is the disagreement this
    module's docstring says a dashboard must never produce.

    Money is different and stays on rows: two stakes on one outcome at two
    prices are two bets with two real outcomes for the bankroll.

    **And a void is not money.** `gate.ledger_from` excludes voids from ROI -
    "a returned stake is not a resolved wager, and Section 12 keeps it as a
    distinct settlement state precisely so it does not get averaged into one" -
    and this filtered on stake alone. A void returns the stake, so it added to
    the denominator and nothing to the numerator, dragging ROI toward zero.
    Ten bets returning +2 units alongside ten voids read **+20.0% at the gate
    and +10.0% here**, for one market, on one screen, with the gate the side
    that promotes.

    Invisible while Phase A stakes nothing. It fires on the first void of
    Phase B.

    Voids stay in the `voids` COUNT, which is a count and not money, and comes
    from the observation side above.
    """
    observed = status.first_observation_per_outcome(rows)
    staked = staked_wagers(rows)
    units_staked = sum(float(r["stake"]) for r in staked)
    return Standing(
        key=key,
        bets=len(observed),
        wins=sum(1 for r in observed if r["result"] == Result.WON.value),
        losses=sum(1 for r in observed if r["result"] == Result.LOST.value),
        voids=sum(1 for r in observed if r["result"] == Result.VOID.value),
        staked_bets=len(staked),
        units_staked=units_staked,
        units_net=sum(float(r["returned"]) for r in staked) - units_staked,
    )


def leaderboard(grouped: dict[str, list[dict]]) -> list[Standing]:
    """Standings for pre-grouped settled rows, best unit ROI first.

    Ranked on unit ROI rather than hit rate, and markets with no staked bets sort
    last rather than first. A market that has never staked anything has no
    return, and letting None sort as zero would place every Phase A market above
    every losing Phase B one - which reads as a ranking and is not one.
    """
    standings = [_standing(key, rows) for key, rows in grouped.items() if rows]
    return sorted(standings, key=lambda s: (s.roi is None, -(s.roi or 0.0)))


def group_by_sport(
    rows_by_market: dict[tuple[str, str], list[dict]], registry: Registry
) -> dict[str, list[dict]]:
    """Roll per-(league, market) rows up to the sport the registry assigns.

    Via the registry rather than a hardcoded map, so adding a sport stays the
    config edit Section 5 promises. A league the registry does not know is
    grouped under its own key rather than dropped - silently omitting it would
    make the leaderboard's totals disagree with the per-market panels.
    """
    out: dict[str, list[dict]] = {}
    for (league_key, _market), rows in rows_by_market.items():
        league = registry.leagues.get(league_key)
        key = league.sport if league else f"unregistered:{league_key}"
        out.setdefault(key, []).extend(rows)
    return out


def group_by_market_type(
    rows_by_market: dict[tuple[str, str], list[dict]],
) -> dict[str, list[dict]]:
    """Roll up by market rather than by league: match winner vs totals vs props."""
    out: dict[str, list[dict]] = {}
    for (_league, market_key), rows in rows_by_market.items():
        out.setdefault(market_key, []).extend(rows)
    return out


# --------------------------------------------------------------------------
# Panels
# --------------------------------------------------------------------------


def _pct(value: float | None, width: int = 7) -> str:
    return "n/a".rjust(width) if value is None else f"{value:+.2%}".rjust(width)


def _rate(value: float | None, width: int = 9) -> str:
    return "n/a".rjust(width) if value is None else f"{value:.1%}".rjust(width)


def hit_rate_panel(standings: list[Standing]) -> str:
    """Raw counts only. No money appears in this panel at all."""
    lines = [
        "RAW HIT RATE",
        "  Counts only - says nothing about profit.",
        "",
        f"  {'':<22}{'bets':>8}{'won':>8}{'lost':>8}{'void':>7}{'win %':>9}",
    ]
    if not standings:
        return "\n".join(lines + ["  Nothing settled yet."])
    lines += [
        f"  {s.key:<22}{s.bets:>8}{s.wins:>8}{s.losses:>8}{s.voids:>7}"
        f"{_rate(s.hit_rate)}"
        for s in standings
    ]
    return "\n".join(lines)


def unit_pnl_panel(standings: list[Standing]) -> str:
    """The bottom line. No win counts appear in this panel at all."""
    lines = ["UNIT-BASED P&L", ""]
    lines += [f"  {line}" for line in UNIT_PNL_HELP.splitlines()]
    lines += ["", f"  {'':<22}{'bets':>10}{'staked':>10}{'net':>10}{'ROI':>10}"]
    if not standings:
        return "\n".join(lines + ["  Nothing staked yet."])
    for s in standings:
        if s.staked_bets == 0:
            lines.append(f"  {s.key:<22}{'-':>10}{'-':>10}{'-':>10}{'no stakes':>10}")
            continue
        lines.append(
            f"  {s.key:<22}{s.staked_bets:>10}{s.units_staked:>10.1f}"
            f"{s.units_net:>+10.1f}{_pct(s.roi, 10)}"
        )
    return "\n".join(lines)


def leaderboard_panel(by_sport: list[Standing], by_market_type: list[Standing]) -> str:
    lines = ["CROSS-SPORT / CROSS-MARKET LEADERBOARD", "", "  By sport"]
    lines += [f"    {line}" for line in _standing_rows(by_sport)]
    lines += ["", "  By market type"]
    lines += [f"    {line}" for line in _standing_rows(by_market_type)]
    return "\n".join(lines)


def _standing_rows(standings: list[Standing]) -> list[str]:
    if not standings:
        return ["nothing settled yet"]
    rows = [f"{'':<20}{'bets':>8}{'win %':>9}{'unit ROI':>11}"]
    rows += [
        f"{s.key:<20}{s.bets:>8}{_rate(s.hit_rate)}{_pct(s.roi, 11)}"
        for s in standings
    ]
    return rows


def behavioural_panel() -> str:
    return "\n".join(
        ["POPULATION BETTOR BEHAVIOUR (Section 17)", ""]
        + [f"  {line}" for line in BEHAVIOURAL_BLOCKED.splitlines()]
    )


def suspect_panel(by_reason, newest) -> str:
    """Section 4's data-validation suspect log, which had no reader at all.

    The schema carries a partial index built for this exact query - `WHERE
    reviewed_at IS NULL` - and nothing ever ran it. 102 genuine entries sat
    unread for two days and contained an exchange producing incoherent 1X2
    books that were being averaged into `consensus_prob_*`, the model's most
    important input.

    Counts first, because they say whether to look; the newest few in full,
    because only the details say at what.

    Says outright that nothing marks a row reviewed. There is no review command
    in this package, so every entry ever written is "pending" - and a panel
    implying a workflow that does not exist is worse than one admitting there
    is none.
    """
    lines = ["DATA VALIDATION SUSPECTS (Section 4)", ""]
    if not by_reason:
        return "\n".join(
            lines + ["  Nothing flagged. The gate ran and found nothing."]
        )
    for reason, count, last in by_reason:
        lines.append(f"  {reason:24}{count:>6}   newest {last:%Y-%m-%d %H:%M}")
    lines += ["", "  Newest:"]
    lines += [
        f"    {at:%m-%d %H:%M}  {event or provider}  {detail}"
        for at, provider, event, detail in newest
    ]
    lines += [
        "",
        "  Every row reads as pending because nothing sets `reviewed_at` -",
        "  there is no review command here, and a count that implies one",
        "  would be a workflow this system does not have.",
    ]
    return "\n".join(lines)


def calibration_panel(rows: list[dict], *, bins: int = 10) -> str:
    """Predicted probability against observed rate, per band.

    The per-band breakdown of the expected calibration error `status` prints,
    and it is `paper.calibration_bins` rather than a second copy of the same
    loop - which is what it was, identical line for line. This panel exists to
    EXPLAIN that number, so a binning that drifted from it would show a table
    that does not add up to the statistic beside it.

    Voids are dropped rather than counted as losses, by the same rule and for
    the same reason: a postponement is not a failed prediction.
    """
    observations = [
        (float(r["predicted_probability"]), Result(r["result"]))
        for r in rows
    ]
    banded = calibration_bins(observations, bins=bins)
    lines = ["CALIBRATION / RELIABILITY", ""]
    if not banded:
        return "\n".join(
            lines + ["  Nothing decided yet - which is not 'perfectly calibrated'."]
        )

    lines.append(f"  {'band':<16}{'n':>5}{'predicted':>12}{'observed':>11}{'gap':>9}")
    for band in banded:
        lines.append(
            f"  {f'{band.low:.0%}-{band.high:.0%}':<16}{band.count:>5}"
            f"{band.predicted:>12.1%}{band.observed:>11.1%}"
            # The two rates are percentages; their DIFFERENCE is points.
            f"{probability_points(band.gap):>9}"
        )
    return "\n".join(lines)


def recommendations_panel(
    picks: list[confidence.RankedPick], *, top_n: int = confidence.DEFAULT_TOP_N
) -> str:
    """Section 18's live recommendations panel: Section 15's two display modes.

    The full browsable candidate list and the filtered top N, from
    `confidence.render` rather than rendered again here - the tier a pick
    carries in this panel has to be the same tier the handoff report gives it,
    and two renderers is how that stops being true.

    An empty panel says nothing is open, which is not the same as nothing being
    worth backing; `confidence.render` already distinguishes those two below.
    """
    lines = ["LIVE RECOMMENDATIONS (Sections 15, 18)", ""]
    if not picks:
        return "\n".join(
            lines
            + [
                "  Nothing open. No fixture currently has an unsettled prediction -",
                "  which is not the same as every candidate having been rejected.",
            ]
        )
    return "\n".join(lines + [_indent(confidence.render(picks, top_n=top_n))])


def _phase_panel(statuses: list[status.MarketStatus]) -> str:
    lines = ["PHASE STATUS (Section 11)", ""]
    if not statuses:
        return "\n".join(lines + ["  No market has been observed yet."])
    # Padding the MARKET alone left the combined label varying from 18 to 29
    # characters, so every column after it went ragged the moment a league with
    # a long key had a market - which is all nine of them. Taken from the rows
    # rather than from a literal: a literal is right until the next league key
    # is longer than the one it was measured on, which is the shape this file
    # records under "one statistic, computed four ways".
    width = max(len(f"{s.league_key}/{s.market_key}") for s in statuses) + 2
    for s in statuses:
        bar = f"{s.progress:.0%}" if s.phase.value == "A" else "-"
        label = f"{s.league_key}/{s.market_key}"
        lines.append(
            f"  {label:<{width}}Phase {s.phase.value}"
            f"   {s.settled:>5} settled   Phase A progress {bar}"
        )
        lines.append(f"      {s.assessment.reason}")
    return "\n".join(lines)


def _indent(block: str, *, by: str = "  ") -> str:
    return "\n".join(by + line if line else line for line in block.splitlines())


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------


def _service_panel(health: service.ServiceHealth | None, now: datetime) -> str:
    """Section 22's "last successful tick" indicator, first on the report.

    First because every number below it is only as current as the loop that
    produced it: a dashboard reporting a healthy ROI from a pipeline that
    stopped three days ago is describing history while looking like status.

    None means the health could not be read - which is not "healthy", and the
    panel says so rather than omitting itself.
    """
    if health is None:
        return (
            "AUTOPILOT / SERVICE HEALTH (Sections 11, 22)\n"
            "\n"
            "  Could not be read. That is not the same as 'running' - every\n"
            "  panel below may be describing a pipeline that has stopped."
        )
    return service.render(health, now=now)


def render(
    *,
    market_statuses: list[status.MarketStatus],
    rows_by_market: dict[tuple[str, str], list[dict]],
    registry: Registry,
    safeguards: list[risk.SafeguardStatus],
    bucket_stats: list[buckets.BucketStats],
    # The unselected, deduplicated companion. None means the calibration half
    # is not graded rather than graded on the staked rows, which are selected
    # on the model being above the market.
    bucket_calibration: list[buckets.BucketStats] | None = None,
    # Carried through rather than dropped: a bucket table that silently omits
    # bets no band covered describes a strategy nobody ran.
    bucket_uncovered: int = 0,
    service_health: service.ServiceHealth | None = None,
    gate_assessments: list[gate.GateAssessment] | None = None,
    phases: dict[tuple[str, str], gate.Phase] | None = None,
    # Whether the CLV criteria in `gate_assessments` were actually measured.
    # The panel states it either way, because a CLV column of `??` with no
    # explanation reads as a data fault rather than as a cost this view declined.
    gate_clv_measured: bool = False,
    open_picks: list[confidence.RankedPick] | None = None,
    # Section 4's suspect log. None means it was not read, and the panel says
    # so rather than rendering "nothing flagged" - which is the difference
    # between a gate that found nothing and a gate nobody asked.
    suspects: tuple[list, list] | None = None,
    now: datetime | None = None,
) -> str:
    """The whole report, panels in Section 18's order."""
    now = now or datetime.now(UTC)
    per_market = {
        f"{league}/{market}": rows for (league, market), rows in rows_by_market.items()
    }
    all_rows = [row for rows in rows_by_market.values() for row in rows]
    # What the pooled bucket table actually pools, counted rather than stated.
    # A literal "every reported league" is true of the bare invocation and a
    # lie of `dashboard epl`, and this file has already been the place where a
    # restated fact drifted from the one the code was using.
    bucket_scope = (
        f"pooled across {len({lg for lg, _ in rows_by_market})} league(s) "
        f"and {len({mk for _, mk in rows_by_market})} market(s)"
    )

    return "\n".join(
        [
            f"BETTER-BETTOR DASHBOARD    {now:%Y-%m-%d %H:%M UTC}",
            "",
            _service_panel(service_health, now),
            "",
            recommendations_panel(open_picks or []),
            "",
            _phase_panel(market_statuses),
            "",
            gate.summary_panel(
                gate_assessments or [],
                phases=phases,
                clv_measured=gate_clv_measured,
            ),
            "",
            hit_rate_panel(leaderboard(per_market)),
            "",
            unit_pnl_panel(leaderboard(per_market)),
            "",
            leaderboard_panel(
                leaderboard(group_by_sport(rows_by_market, registry)),
                leaderboard(group_by_market_type(rows_by_market)),
            ),
            "",
            "ODDS BUCKETS (Section 14)",
            "",
            # Pooled across every market on the report, and labelled as pooled.
            # Per-market bucket tables are what `buckets <league>` prints; this
            # panel is the roll-up, and calling it anything else would invite a
            # reader to attribute a pooled calibration gap to one market.
            _indent(
                buckets.render(
                    bucket_stats,
                    league_key="all reported",
                    market_key="all reported",
                    scope=bucket_scope,
                    source="paper ledger",
                    calibration=bucket_calibration,
                    uncovered=bucket_uncovered,
                )
            ),
            "",
            # Observations, not rows, for the reason `_standing` already uses
            # them: `predict` re-logs an outcome whenever its price moves, so a
            # curve built from rows is weighted by how volatile each fixture
            # was rather than by how often the model was right. This is the
            # panel where that matters most - Phase A's exit is graded on
            # calibration, and CLAUDE.md called it "the worse half" of the
            # row-versus-observation defect. The fix landed in `status` and in
            # `_standing` and stopped one panel short.
            calibration_panel(status.first_observation_per_outcome(all_rows)),
            "",
            "SAFEGUARDS (Section 13)",
            "",
            _indent(risk.render(safeguards)),
            "",
            (
                suspect_panel(*suspects)
                if suspects is not None
                else "DATA VALIDATION SUSPECTS (Section 4)\n\n"
                "  Not read in this view."
            ),
            "",
            behavioural_panel(),
        ]
    )


def _current_key(row: dict, registry: Registry) -> str:
    """The event_key this prediction's fixture would be given today.

    Falls back to the stored key rather than guessing: a row whose event has no
    team names (or an unregistered league) is left under its own identity, which
    at worst restores the old behaviour for that one row.
    """
    home, away = row.get("home_team"), row.get("away_team")
    if not home or not away:
        return row["event_key"]
    try:
        return reconcile.rebuild_key(
            row["league_key"], home, away, row.get("commence_time"), registry
        )
    except (KeyError, LookupError, ValueError):
        return row["event_key"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="The Section 18 dashboard for every registered market."
    )
    parser.add_argument(
        "leagues",
        nargs="*",
        help="Leagues to report on. Default: every registered league.",
    )
    args = parser.parse_args(argv)

    # Every other CLI in the package does this and this one did not, so the
    # dashboard could not reach the database from a clean shell at all - it
    # raised on the missing DSN before rendering a single panel. Found by
    # running it; no test covers `main`, since the fixtures go in below it.
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")

    from better_bettor.storage import db

    registry = load_registry()
    league_keys = args.leagues or list(registry.leagues)

    rows_by_market: dict[tuple[str, str], list[dict]] = {}
    statuses: list[status.MarketStatus] = []
    safeguards: list[risk.SafeguardStatus] = []
    assessments: list[gate.GateAssessment] = []
    open_rows: list[dict] = []
    phases: dict[tuple[str, str], gate.Phase] = {}
    family_size = gate.family_size_for(registry)

    service_health: service.ServiceHealth | None = None
    with db.connect() as conn:
        # Section 4's suspect log, read for the first time by anything in
        # this package. Two defects had been sitting in it for two days.
        suspects = db.pending_validation_issues(conn)
        service_health = service.health_from_db(conn)
        for league_key in league_keys:
            league = registry.leagues.get(league_key)
            if league is None:
                print(f"unregistered league: {league_key}")
                continue
            # Only the markets the pipeline models. Section 6's catalog also
            # lists provider-native keys that ingestion stores and nothing
            # predicts; a row of dashes for each is noise, not information.
            modelled, _uncovered = service.modelled_markets(league)
            for market_key in modelled:
                rows = db.settled_predictions(conn, league_key, market_key)
                rows_by_market[(league_key, market_key)] = rows
                open_rows += db.open_predictions(
                    conn, league_key, market_key=market_key
                )
                market_status = status.status_for(conn, league_key, market_key)
                if market_status is not None:
                    statuses.append(market_status)
                    phases[(league_key, market_key)] = market_status.phase
                assessments.append(
                    gate.assess(
                        gate.ledger_from(rows),
                        league_key=league_key,
                        market_key=market_key,
                        clv_measurable=league.market(market_key).clv_measurable,
                        family_size=family_size,
                        # Left unmeasured on purpose - see `clv_measured=False`
                        # below. None blocks, so this view can only ever be
                        # stricter than the gate, never more permissive.
                        clv_beat_rate=None,
                        clv_interval=None,
                        clv_covers_vig=None,
                    )
                )
                safeguards.append(
                    risk.assess(
                        league_key=league_key,
                        market_key=market_key,
                        # Nothing is armed. Section 20's arm step is manual and
                        # has never been taken, so this is a fact rather than a
                        # default - and the panel reads paper mode because of it.
                        armed=False,
                        exposure=risk.Exposure(
                            bankroll=db.current_bankroll(conn, league_key, market_key),
                            open_stake=0.0,
                        ),
                        now=datetime.now(UTC),
                    )
                )

    all_rows = [row for rows in rows_by_market.values() for row in rows]
    # Money from rows, calibration from observations - and the calibration
    # sample must also be UNSELECTED, because a stake is placed only where the
    # model is above the market and a gap measured there is negative whatever
    # the model does. Both splits are already made elsewhere in this file; this
    # panel made neither.
    bucket_stats, uncovered = buckets.summarize(buckets.bets_from_paper(all_rows))
    bucket_calibration, _ = buckets.summarize(
        buckets.bets_from_paper(
            status.first_observation_per_outcome(all_rows), include_unbacked=True
        )
    )
    # Section 15's ranking is graded against the SAME odds-bucket history the
    # confidence tiers are earned from, so it is built after the buckets rather
    # than inside the loop above.
    open_picks = confidence.picks_from_open(
        open_rows,
        # The UNSELECTED bucket history, not the staked one. A stake is placed
        # only where the model is above the market, so a calibration gap
        # measured on staked rows is negative whatever the model does - and
        # Section 15 reads that gap to decide whether a band has earned the
        # high-confidence tier. In Phase A nothing is staked so the difference
        # is invisible; from Phase B it would deny the top tier structurally.
        bucket_calibration,
        # One fixture, one candidate. An alias applied after a prediction was
        # logged leaves that row open under the superseded key, so ranking on
        # the stored key offered the same match two and three times over, at
        # prices only the newest of them still carries. `rebuild_key` is the
        # same question `reconcile` asks of every stored event.
        resolve_event_key=lambda row: _current_key(row, registry),
    )
    print(
        render(
            market_statuses=statuses,
            rows_by_market=rows_by_market,
            registry=registry,
            safeguards=safeguards,
            bucket_stats=bucket_stats,
            bucket_calibration=bucket_calibration,
            bucket_uncovered=uncovered,
            service_health=service_health,
            gate_assessments=assessments,
            phases=phases,
            open_picks=open_picks,
            suspects=suspects,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
