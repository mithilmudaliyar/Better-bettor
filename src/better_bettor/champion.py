"""Champion/challenger, and the quarantine that keeps a loser reviewable.

    uv run python -m better_bettor.champion retrain epl --window 3800
    uv run python -m better_bettor.champion review

Section 10 exists because of a specific failure mode: a system that "learns from
every session" without a validation gate will eventually fit randomness, and
sports outcomes offer a great deal of randomness to fit. The defence is that the
live model is never the newest one - it is the one that has beaten its
predecessor on held-out data by a margin bigger than its own error bars.

Three rules do most of the work:

- **A challenger is never auto-promoted.** It has to win, and winning means a
  paired bootstrap interval on the log-loss delta that excludes zero.
- **A loser is quarantined, not discarded.** More data may yet settle whether it
  was signal or noise, and a deleted challenger can never be re-tried.
- **Retirement takes N consecutive failures and is logged.** A silent drop and a
  considered rejection look identical afterwards, which is the problem.

Not to be confused with `gate.py`. That is Section 19 and decides whether a
MARKET may graduate toward real money. This is Section 10 and decides which
MODEL drives picks. A market can be nowhere near promotion while its model is
retrained many times.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

from better_bettor.backtest import MIN_TRAIN_ROWS, _feature_names, _fit, _value
from better_bettor.blend import log_loss
from better_bettor.features import MARKETS, MATCH_ODDS, FeatureRow, build_features
from better_bettor.storage import db

# How many resamples the paired bootstrap draws. 2000 places a 95% interval
# stably; more buys precision the underlying sample cannot support.
BOOTSTRAP_RESAMPLES = 2000

# Section 10: retire only after this many consecutive failures. Three, because
# each retry uses a larger data window, and a challenger that has failed on
# three progressively larger windows is not waiting for more evidence.
MAX_CONSECUTIVE_FAILURES = 3

# The fraction of the archive held out for validation. The most RECENT rows,
# never a random sample - a random split lets the model train on matches played
# after the ones it is validated on, which is the look-ahead this whole pipeline
# is built to avoid.
VALIDATION_FRACTION = 0.2


@dataclass(frozen=True)
class ModelSpec:
    """What defines a model, in the form stored in `model_versions.spec`.

    A dataclass rather than a free dict so two specs can be compared, and so
    `changed` can name the difference instead of saying "something".
    """

    window: int | None = None  # None = expanding
    seed: int = 0
    calibrate: bool = False

    def describe(self) -> str:
        window = "expanding" if self.window is None else f"rolling {self.window}"
        return f"{window} window, seed {self.seed}" + (
            ", isotonic" if self.calibrate else ""
        )

    def differs_from(self, other: ModelSpec) -> str:
        parts = [
            f"{name}: {getattr(other, name)!r} -> {getattr(self, name)!r}"
            for name in ("window", "seed", "calibrate")
            if getattr(self, name) != getattr(other, name)
        ]
        return "; ".join(parts) if parts else "nothing"

    def as_json(self) -> str:
        return json.dumps(
            {"window": self.window, "seed": self.seed, "calibrate": self.calibrate},
            sort_keys=True,
        )


CHAMPION_SPEC = ModelSpec()  # expanding window: what the backtest has always used


def spec_for(conn, league_key: str, market_key: str) -> tuple[ModelSpec, str | None]:
    """The spec currently driving picks for this market, and its version.

    **This function is why `model_versions` exists.** Promotion wrote the table
    and `db.current_champion` read it, and `current_champion` had no caller at
    all - so a promoted challenger was recorded as champion and the live loop
    went on fitting the default forever. Section 10's stated job is deciding
    which MODEL drives picks, and the decision was inert: not wrong, just
    disconnected. Nothing has ever been promoted, so nothing has been
    mispredicted - the failure was one `--apply` away, and it would have looked
    like a model change that had happened.

    No promotion means CHAMPION_SPEC and a version of None, and the two are
    reported apart: "the default, never graded" is not "the default, promoted".
    """
    current = db.current_champion(conn, league_key, market_key)
    if current is None:
        return CHAMPION_SPEC, None
    version, _recorded_at, _reason = current
    with conn.cursor() as cur:
        cur.execute(
            "SELECT spec FROM model_versions WHERE version = %s "
            "ORDER BY recorded_at DESC LIMIT 1",
            (version,),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        # A champion whose spec was not stored cannot be reproduced, and
        # guessing the default would silently claim it was the default.
        raise ValueError(
            f"champion {version!r} for {league_key}/{market_key} has no stored "
            "spec, so the model driving picks cannot be reconstructed"
        )
    stored = row[0] if isinstance(row[0], dict) else json.loads(row[0])
    return (
        ModelSpec(
            window=stored.get("window"),
            seed=stored.get("seed", 0),
            calibrate=stored.get("calibrate", False),
        ),
        version,
    )


@dataclass(frozen=True)
class Verdict:
    """The outcome of one champion-versus-challenger comparison."""

    champion_loss: float
    challenger_loss: float
    # challenger - champion. NEGATIVE is an improvement, because lower loss is
    # better; signed this way so the interval reads in the same direction.
    delta: float
    ci_low: float
    ci_high: float
    validation_rows: int
    train_validation_divergence: float | None = None
    #: Training rows per spec, and how many of them carry a market price.
    #: None when it could not be measured - see `price_coverage_note`.
    champion_priced: tuple[int, int] | None = None
    challenger_priced: tuple[int, int] | None = None

    @property
    def promoted(self) -> bool:
        """A real improvement, not a lucky one.

        The whole interval must sit below zero. `delta < 0` alone is "it scored
        better once", which Section 10 names as exactly the thing not to promote
        on.
        """
        return self.ci_high < 0.0

    @property
    def summary(self) -> str:
        direction = "better" if self.delta < 0 else "worse"
        return (
            f"challenger {self.challenger_loss:.4f} vs champion "
            f"{self.champion_loss:.4f} ({direction} by {abs(self.delta):.4f}), "
            f"95% CI [{self.ci_low:+.4f}, {self.ci_high:+.4f}] over "
            f"{self.validation_rows} validation rows"
        )


def paired_bootstrap(
    champion_losses: np.ndarray,
    challenger_losses: np.ndarray,
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = 0,
) -> tuple[float, float, float]:
    """Mean delta and a 95% interval, resampling the PAIRED per-row differences.

    Paired because both models score the same matches. An unpaired comparison
    carries the variance of which matches happened to fall in the window, which
    is far larger than the difference between two models and would drown it -
    the interval would include zero for every challenger, forever.

    Returns `(delta, low, high)`, delta being challenger minus champion.
    """
    if len(champion_losses) != len(challenger_losses):
        raise ValueError("paired comparison needs equal-length loss vectors")
    diffs = np.asarray(challenger_losses, float) - np.asarray(champion_losses, float)
    if len(diffs) < 2:
        # Not measurable. An infinite interval is the honest representation: it
        # includes zero, so nothing is promoted on it.
        return (float(diffs.mean()) if len(diffs) else 0.0), float("-inf"), float("inf")

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(diffs), size=(resamples, len(diffs)))
    means = diffs[idx].mean(axis=1)
    return (
        float(diffs.mean()),
        float(np.percentile(means, 2.5)),
        float(np.percentile(means, 97.5)),
    )


def _row_losses(probabilities: np.ndarray, actual: np.ndarray) -> np.ndarray:
    """Per-row log loss, which is what the paired bootstrap resamples."""
    p = np.clip(probabilities, 1e-9, 1.0 - 1e-9)
    p = p / p.sum(axis=1, keepdims=True)
    return -np.log(p[np.arange(len(actual)), actual])


def _fit_spec(x: np.ndarray, y: np.ndarray, cut: int, spec: ModelSpec):
    """Fit one spec on the training portion, honouring its window."""
    lo = 0 if spec.window is None else max(0, cut - spec.window)
    return _fit(x[lo:cut], y[lo:cut], seed=spec.seed, calibrate=spec.calibrate)


def price_coverage_note(verdict: Verdict) -> list[str]:
    """What a window change did to the PRICE, which is the thing that matters.

    Silent when the two specs saw the same share, which is the case for every
    change that is not a window change. Loud when the priced rows are
    identical, because then the window is not adding price information at all
    - it is only removing rows that have none, and `changed  window: None ->
    2800` describes the wrong mechanism on the report where a human decides.
    """
    champ, chall = verdict.champion_priced, verdict.challenger_priced
    if champ is None or chall is None or champ == chall:
        return []
    coverage = (
        f"  price coverage  champion {champ[1]}/{champ[0]} ({champ[1] / champ[0]:.0%})"
        f"  challenger {chall[1]}/{chall[0]} ({chall[1] / chall[0]:.0%})"
    )
    lines = [coverage]
    if champ[1] == chall[1]:
        lines.append(
            "                  the SAME priced rows in both - this window "
            "changes only how many unpriced rows dilute them"
        )
    return lines


def _priced_rows(x: np.ndarray, names: list[str], cut: int, spec: ModelSpec):
    """How many of a spec's training rows carry a market price at all.

    CLAUDE.md records that "every window experiment in this file is partly a
    priced-era experiment and does not look like one" - the archive's results
    start in 2005 and its prices in 2012 (h2h) or 2019 (totals), so shortening
    the window necessarily raises the share of rows that have a price.

    Measured on la_liga totals 2026-08-28, it is stronger than "partly":

        champion  expanding   6270 rows, 1098 priced (18%), from 2005-09-30
        challenger     2800   2800 rows, 1098 priced (39%), from 2015-01-12
        challenger     3800   3800 rows, 1098 priced (29%), from 2012-04-06

    **The same 1,098 priced rows in all three.** The shorter window adds no
    price information whatever; it only removes rows that have none. So
    `changed  window: None -> 2800` is true and describes the wrong mechanism,
    on the report where a human decides whether to keep pursuing the idea.

    Reported, not corrected: which of the two a challenger is testing is
    exactly the judgement Section 10 asks a human for, and this is the number
    that judgement needs. Returns None when the market has no price column at
    all, which is unmeasured rather than zero.
    """
    price = [j for j, n in enumerate(names) if n.startswith("consensus_prob_")]
    if not price:
        return None
    lo = 0 if spec.window is None else max(0, cut - spec.window)
    window = x[lo:cut][:, price]
    return cut - lo, int((~np.isnan(window).all(axis=1)).sum())


def compare(
    rows: list[FeatureRow],
    *,
    market: str = MATCH_ODDS,
    champion: ModelSpec = CHAMPION_SPEC,
    challenger: ModelSpec,
    validation_fraction: float = VALIDATION_FRACTION,
) -> Verdict | None:
    """Train both specs and grade them on a held-out RECENT window.

    Recent, never random. A random split trains on matches played after the ones
    it validates on, and the resulting number looks like evidence while being
    the look-ahead this pipeline exists to prevent.

    None when there is not enough data to train and validate - an absent
    comparison, which blocks promotion, rather than a delta of zero.
    """
    definition = MARKETS[market]
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    cut = int(len(ordered) * (1.0 - validation_fraction))
    if cut < MIN_TRAIN_ROWS or cut >= len(ordered):
        return None

    names = _feature_names(ordered, False)
    x = np.array([[_value(r.features.get(n)) for n in names] for r in ordered], float)
    y = np.array([definition.labels.index(r.label) for r in ordered])

    champ = _fit_spec(x, y, cut, champion)
    chall = _fit_spec(x, y, cut, challenger)

    champ_losses = _row_losses(champ.predict_proba(x[cut:]), y[cut:])
    chall_losses = _row_losses(chall.predict_proba(x[cut:]), y[cut:])
    delta, low, high = paired_bootstrap(champ_losses, chall_losses)

    # Section 10 names this explicitly. A challenger scoring far better in
    # training than in validation is fitting the training window, and a large
    # divergence beside a small delta is the signature of exactly that.
    lo = 0 if challenger.window is None else max(0, cut - challenger.window)
    train_loss = log_loss(chall.predict_proba(x[lo:cut]), y[lo:cut])
    validation_loss = float(chall_losses.mean())

    return Verdict(
        champion_loss=float(champ_losses.mean()),
        challenger_loss=validation_loss,
        delta=delta,
        ci_low=low,
        ci_high=high,
        validation_rows=len(chall_losses),
        train_validation_divergence=validation_loss - train_loss,
        champion_priced=_priced_rows(x, names, cut, champion),
        challenger_priced=_priced_rows(x, names, cut, challenger),
    )


# --------------------------------------------------------------------------
# Reviewing the quarantine (Section 10's "analyse the overfit log")
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SuspectReview:
    """One quarantined challenger, with a read on whether it looks like drift.

    The judgement is deliberately shallow and says so. Section 10 asks for
    plausible real drift to be separated from pure noise-fitting, and the half a
    program can do is the statistical half - sample size, divergence,
    consistency. Whether a transfer window or a rule change explains it is a
    human's call, and pretending otherwise puts a confident label on a guess.
    """

    league_key: str
    market_key: str
    challenger: str
    attempts: int
    latest_delta: float
    latest_ci: tuple[float, float]
    validation_rows: int
    divergence: float | None
    changed: str

    @property
    def verdict(self) -> str:
        if self.validation_rows < MIN_TRAIN_ROWS:
            return "too little data to tell"
        if self.divergence is not None and self.divergence < -0.02:
            # Validation loss well BELOW training loss is not overfitting; it is
            # usually an easier validation window, and worth saying rather than
            # scoring as a pass.
            return "validated easier than it trained - check the window"
        if self.divergence is not None and self.divergence > 0.02:
            return "noise-fitting: trained well ahead of validation"
        if self.latest_delta < 0 and self.latest_ci[1] > 0:
            return "improves but not significantly - more data may settle it"
        return "no improvement"

    @property
    def near_retirement(self) -> bool:
        return self.attempts >= MAX_CONSECUTIVE_FAILURES - 1


def review_suspects(rows: list[dict]) -> list[SuspectReview]:
    """Collapse the quarantine log to one entry per challenger, worst first.

    One per challenger rather than one per attempt: the log is append-only, and
    a challenger that failed three times is one thing to look at, not three.

    Grouped by what CHANGED, for the reason `db.count_quarantines` records:
    the version string carries the training archive's size and end date, both
    of which move every time `cycle` backfills, so the same proposal retried
    tomorrow is a different string. Keyed on the version this function's own
    docstring could not do what it says - three failures of one idea appeared
    as three separate ideas that had each failed once.

    `attempts` is the larger of the rows in the group and the largest stored
    `attempt`. Both can only under-count and they do so for different reasons:
    the column holds what the code believed at the time, and every historical
    entry was written as 1 by the counting defect above; the row count is what
    the append-only log actually holds. Taking the max is right in both
    directions and wrong in neither.
    """
    by_change: dict[tuple[str, str, str], list[dict]] = {}
    for row in rows:
        key = (row["league_key"], row["market_key"], row["changed"])
        by_change.setdefault(key, []).append(row)

    reviews = []
    for (league, market, _changed), attempts in by_change.items():
        latest = max(attempts, key=lambda r: r["logged_at"])
        quarantined = [r for r in attempts if r.get("outcome") == "quarantined"]
        reviews.append(
            SuspectReview(
                league_key=league,
                market_key=market,
                # The most recent version to carry this change. The older ones
                # differ only in how much archive they were fitted on.
                challenger=latest["challenger"],
                attempts=max(
                    len(quarantined) or len(attempts),
                    max(int(r["attempt"]) for r in attempts),
                ),
                latest_delta=float(latest["delta"]),
                latest_ci=(float(latest["ci_low"]), float(latest["ci_high"])),
                validation_rows=int(latest["validation_rows"]),
                divergence=(
                    None
                    if latest["train_validation_divergence"] is None
                    else float(latest["train_validation_divergence"])
                ),
                changed=latest["changed"],
            )
        )
    return sorted(reviews, key=lambda r: (-r.attempts, r.league_key, r.market_key))


def render_review(reviews: list[SuspectReview]) -> str:
    if not reviews:
        return (
            "Overfit-suspect log is empty.\n\n"
            "  That means no challenger has failed the gate yet - not that none\n"
            "  could. It is an absence of entries, not a clean bill of health."
        )
    lines = [f"Overfit-suspect log - {len(reviews)} quarantined challenger(s)", ""]
    for r in reviews:
        flag = "   RETIRING NEXT" if r.near_retirement else ""
        divergence = (
            "not recorded" if r.divergence is None else f"{r.divergence:+.4f}"
        )
        delta_line = (
            f"    delta        {r.latest_delta:+.4f} "
            f"CI [{r.latest_ci[0]:+.4f}, {r.latest_ci[1]:+.4f}] "
            f"on {r.validation_rows} rows"
        )
        lines += [
            f"  {r.league_key} / {r.market_key}{flag}",
            f"    challenger   {r.challenger}",
            f"    changed      {r.changed}",
            f"    attempts     {r.attempts} of {MAX_CONSECUTIVE_FAILURES}",
            delta_line,
            f"    divergence   {divergence}",
            f"    read         {r.verdict}",
            "",
        ]
    lines += [
        "  The read is the statistical half only. Whether a transfer window, a",
        "  rule change or a new format explains any of these is a human's call,",
        "  and Section 10 asks for that judgement rather than for a label.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The retrain cycle
# --------------------------------------------------------------------------


@dataclass
class RetrainOutcome:
    league_key: str
    market_key: str
    verdict: Verdict | None
    promoted: bool
    challenger_version: str
    champion_version: str
    changed: str
    attempt: int = 1
    retired: bool = False
    notes: list[str] = field(default_factory=list)


def version_of(spec: ModelSpec, market: str, rows: int, through: datetime) -> str:
    """A version string that says what the model IS, not a hash of it.

    The things that change a prediction here are the market, how much history
    was fitted, where that history stopped, and the window - which is the whole
    point of the first real challenger. A hash would be unique and tell a reader
    nothing.
    """
    window = "exp" if spec.window is None else f"roll{spec.window}"
    return f"logreg-{market}-{window}-n{rows}-through{through:%Y%m%d}"


def retrain(
    conn,
    league_key: str,
    *,
    market: str = MATCH_ODDS,
    challenger_spec: ModelSpec,
    champion_spec: ModelSpec = CHAMPION_SPEC,
    apply: bool = False,
) -> RetrainOutcome:
    """One champion/challenger cycle for one market.

    `apply=False` by default, so a retrain is a report until someone asks for it
    to be recorded. The gate's verdict is the same either way - what changes is
    whether the promotion or the quarantine entry is written down.
    """
    matches, odds = db.load_training_matches(conn, league_key, market_key=market)
    changed = challenger_spec.differs_from(champion_spec)
    if not matches:
        return RetrainOutcome(
            league_key, market, None, False, "", "", changed,
            notes=[f"no archive for {league_key}/{market} - run backfill first"],
        )

    rows = build_features(matches, odds, market=market)
    ordered = sorted(rows, key=lambda r: (r.kickoff, r.event_key))
    through = ordered[-1].kickoff
    champion_version = version_of(champion_spec, market, len(ordered), through)
    challenger_version = version_of(challenger_spec, market, len(ordered), through)

    verdict = compare(
        rows, market=market, champion=champion_spec, challenger=challenger_spec
    )
    if verdict is None:
        return RetrainOutcome(
            league_key, market, None, False, challenger_version, champion_version,
            changed,
            notes=["not enough data to train and validate - no comparison made"],
        )

    attempt = 1 + db.count_quarantines(conn, league_key, market, changed)
    outcome = RetrainOutcome(
        league_key=league_key,
        market_key=market,
        verdict=verdict,
        promoted=verdict.promoted,
        challenger_version=challenger_version,
        champion_version=champion_version,
        changed=changed,
        attempt=attempt,
        retired=(not verdict.promoted and attempt >= MAX_CONSECUTIVE_FAILURES),
    )
    if apply:
        _record(conn, outcome, challenger_spec, len(ordered), through)
    return outcome


def _record(
    conn, outcome: RetrainOutcome, spec: ModelSpec, rows: int, through: datetime
) -> None:
    verdict = outcome.verdict
    if verdict is None:
        return
    if outcome.promoted:
        db.record_model_version(
            conn,
            league_key=outcome.league_key,
            market_key=outcome.market_key,
            version=outcome.challenger_version,
            role="champion",
            trained_rows=rows,
            trained_through=through,
            spec=spec.as_json(),
            reason=f"beat champion: {verdict.summary}",
        )
    else:
        db.record_overfit_suspect(
            conn,
            league_key=outcome.league_key,
            market_key=outcome.market_key,
            challenger=outcome.challenger_version,
            champion=outcome.champion_version,
            delta=verdict.delta,
            ci_low=verdict.ci_low,
            ci_high=verdict.ci_high,
            train_validation_divergence=verdict.train_validation_divergence,
            validation_rows=verdict.validation_rows,
            changed=outcome.changed,
            attempt=outcome.attempt,
            outcome="retired" if outcome.retired else "quarantined",
        )
        if outcome.retired:
            db.record_model_version(
                conn,
                league_key=outcome.league_key,
                market_key=outcome.market_key,
                version=outcome.challenger_version,
                role="retired",
                trained_rows=rows,
                trained_through=through,
                spec=spec.as_json(),
                reason=(
                    f"failed the gate {outcome.attempt} consecutive times: "
                    f"{verdict.summary}"
                ),
            )
    conn.commit()


def render_retrain(outcome: RetrainOutcome) -> str:
    lines = [
        f"Champion/challenger - {outcome.league_key}, {outcome.market_key}",
        "",
        f"  champion    {outcome.champion_version or '(none)'}",
        f"  challenger  {outcome.challenger_version or '(none)'}",
        f"  changed     {outcome.changed}",
        "",
    ]
    if outcome.verdict is None:
        lines += [f"  {note}" for note in outcome.notes]
        lines += [
            "",
            "  No comparison was made, so nothing is promoted. An absent result",
            "  is not a passed one.",
        ]
        return "\n".join(lines)

    v = outcome.verdict
    divergence = (
        "not measured"
        if v.train_validation_divergence is None
        else f"{v.train_validation_divergence:+.4f}"
    )
    lines += [f"  {v.summary}", f"  train vs validation divergence  {divergence}"]
    lines += price_coverage_note(v)
    lines += [""]
    if outcome.promoted:
        lines += [
            "  PROMOTED - the whole interval sits below zero, so the improvement",
            "  is larger than its own error bars.",
        ]
    else:
        why = (
            "the interval includes zero, so this is 'it scored better once'"
            if v.delta < 0
            else "the challenger is worse"
        )
        quarantine_line = (
            f"  QUARANTINED (attempt {outcome.attempt} of "
            f"{MAX_CONSECUTIVE_FAILURES}) - {why}."
        )
        lines += [
            quarantine_line,
            "  Kept, not discarded: the next retrain re-tries it against a larger",
            "  window, and more data may yet settle whether it was signal.",
        ]
        if outcome.retired:
            lines += [
                "",
                f"  RETIRED - failed {outcome.attempt} consecutive times on",
                "  progressively larger windows. Logged as a decision, not",
                "  silently dropped.",
            ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description="Section 10 champion/challenger.")
    sub = parser.add_subparsers(dest="command", required=True)

    rt = sub.add_parser("retrain", help="run one champion/challenger cycle")
    rt.add_argument("league")
    rt.add_argument("--market", default=MATCH_ODDS, choices=sorted(MARKETS))
    rt.add_argument(
        "--window",
        type=int,
        help="challenger's rolling training window in matches; omit for expanding",
    )
    rt.add_argument(
        "--apply",
        action="store_true",
        help="record the promotion or the quarantine entry, rather than only "
        "reporting it",
    )

    rv = sub.add_parser("review", help="analyse the overfit-suspect log")
    rv.add_argument("--league")
    rv.add_argument("--market")

    args = parser.parse_args(argv)
    with db.connect() as conn:
        if args.command == "review":
            print(
                render_review(
                    review_suspects(
                        db.load_overfit_suspects(
                            conn, league_key=args.league, market_key=args.market
                        )
                    )
                )
            )
            return 0

        challenger = ModelSpec(window=args.window)
        if challenger == CHAMPION_SPEC:
            print(
                "The challenger is identical to the champion, so there is "
                "nothing to compare.\nGive it something to change, e.g. "
                "--window 3800."
            )
            return 1
        outcome = retrain(
            conn,
            args.league,
            market=args.market,
            challenger_spec=challenger,
            apply=args.apply,
        )
        print(render_retrain(outcome))
        if args.apply:
            print("\n  recorded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
