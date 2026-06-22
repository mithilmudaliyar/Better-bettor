"""Champion/challenger and the overfit quarantine (Section 10).

Section 10 exists to stop a self-retraining system drifting into noise-chasing,
so these tests are about the ways the gate could let noise through: promoting on
a delta inside its own error bars, comparing unpaired, validating on a random
split, or losing a failed challenger instead of keeping it for re-examination.
"""

import random
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from better_bettor import champion
from better_bettor.champion import (
    CHAMPION_SPEC,
    MAX_CONSECUTIVE_FAILURES,
    ModelSpec,
    RetrainOutcome,
    SuspectReview,
    Verdict,
    compare,
    paired_bootstrap,
    render_retrain,
    render_review,
    retrain,
    review_suspects,
    version_of,
)
from better_bettor.features import FeatureRow

NOW = datetime(2026, 8, 27, tzinfo=UTC)

START = datetime(2020, 1, 1, 15, 0, tzinfo=UTC)


def rows(n=1200, *, seed=0, drift=False):
    """Feature rows whose labels come from the market price.

    With `drift`, the MAPPING changes halfway through while the features do not:
    the second half's labels are drawn from a home-shifted probability that the
    `consensus_prob_*` columns still report unshifted. That is what real concept
    drift looks like — La Liga's Over 2.5 rate moved and the stale years stayed
    in the training window — and it is the one case where forgetting wins.

    Shifting the features alongside the labels, which an earlier version of this
    fixture did, changes nothing at all: the mapping stays identical and both
    windows score the same.
    """
    rng = random.Random(seed)
    out = []
    for i in range(n):
        home = rng.uniform(0.2, 0.6)
        draw = rng.uniform(0.15, 0.3)
        away = max(1.0 - home - draw, 0.05)
        total = home + draw + away
        probs = [home / total, draw / total, away / total]

        if drift and i > n // 2:
            shifted = [probs[0] + 0.25, probs[1], max(probs[2] - 0.25, 0.02)]
            weights = [p / sum(shifted) for p in shifted]
        else:
            weights = probs

        out.append(
            FeatureRow(
                event_key=f"epl:{i:05d}",
                league_key="epl",
                kickoff=START + timedelta(days=i),
                home_team="A",
                away_team="B",
                features={
                    "elo_diff": (probs[0] - probs[2]) * 400,
                    "form_points_home": rng.uniform(0, 3),
                    "form_points_away": rng.uniform(0, 3),
                    # Deliberately the UNSHIFTED probability: a stale price.
                    "consensus_prob_home": probs[0],
                    "consensus_prob_draw": probs[1],
                    "consensus_prob_away": probs[2],
                },
                label=rng.choices("HDA", weights=weights)[0],
            )
        )
    return out


def suspect(**over):
    base = dict(
        league_key="epl",
        market_key="h2h",
        challenger="logreg-h2h-roll3800-n7980-through20260524",
        champion="logreg-h2h-exp-n7980-through20260524",
        delta=-0.0010,
        ci_low=-0.0035,
        ci_high=0.0015,
        train_validation_divergence=0.001,
        validation_rows=1500,
        changed="window: None -> 3800",
        attempt=1,
        outcome="quarantined",
        logged_at=START,
    )
    return {**base, **over}


def held_outcome(**over):
    base = dict(
        league_key="epl",
        market_key="h2h",
        verdict=Verdict(1.0, 0.999, -0.001, -0.004, 0.002, 1500, 0.001),
        promoted=False,
        challenger_version="challenger-v",
        champion_version="champion-v",
        changed="window: None -> 3800",
    )
    return RetrainOutcome(**{**base, **over})


# --------------------------------------------------------------------------
# The paired bootstrap
# --------------------------------------------------------------------------


def test_a_consistently_better_challenger_gets_an_interval_below_zero():
    rng = np.random.default_rng(0)
    champ = rng.normal(1.0, 0.1, 500)
    chall = champ - 0.05  # better on every single row
    delta, _low, high = paired_bootstrap(champ, chall)
    assert delta == pytest.approx(-0.05, abs=1e-9)
    assert high < 0


def test_a_challenger_that_is_better_only_on_average_does_not_clear_it():
    # A tiny mean improvement buried in large per-row noise is exactly the
    # "it scored better once" case Section 10 refuses to promote on.
    rng = np.random.default_rng(1)
    champ = rng.normal(1.0, 1.0, 300)
    chall = champ + rng.normal(-0.01, 1.0, 300)
    _delta, low, high = paired_bootstrap(champ, chall)
    assert low < 0 < high


def test_pairing_is_what_makes_a_small_real_difference_detectable():
    """The reason the comparison is paired at all.

    Both models score the same matches, and match-to-match variance dwarfs the
    difference between two models. Resampling unpaired drowns the signal.
    """
    rng = np.random.default_rng(2)
    champ = rng.normal(1.0, 1.0, 400)
    chall = champ - 0.05

    _d, paired_low, paired_high = paired_bootstrap(champ, chall)
    assert paired_high < 0, "paired sees the consistent improvement"

    # Unpaired: resample each side independently and the interval blows up.
    a = chall[rng.integers(0, 400, size=(2000, 400))].mean(axis=1)
    b = champ[rng.integers(0, 400, size=(2000, 400))].mean(axis=1)
    unpaired = a - b
    assert np.percentile(unpaired, 97.5) > 0, "unpaired cannot see it"
    assert (paired_high - paired_low) < (
        np.percentile(unpaired, 97.5) - np.percentile(unpaired, 2.5)
    )


def test_too_few_rows_gives_an_infinite_interval_rather_than_a_confident_one():
    delta, low, high = paired_bootstrap(np.array([1.0]), np.array([0.5]))
    assert low == float("-inf") and high == float("inf")
    # Which means nothing can be promoted on it.
    assert not Verdict(1.0, 0.5, delta, low, high, 1).promoted


def test_mismatched_lengths_are_an_error_not_a_truncation():
    with pytest.raises(ValueError, match="equal-length"):
        paired_bootstrap(np.array([1.0, 2.0, 3.0]), np.array([1.0]))


# --------------------------------------------------------------------------
# What counts as winning
# --------------------------------------------------------------------------


def test_scoring_better_is_not_enough_the_interval_must_exclude_zero():
    better_once = Verdict(1.0, 0.99, -0.01, -0.03, 0.01, 500)
    assert better_once.delta < 0
    assert not better_once.promoted, "Section 10 refuses 'it scored better once'"

    convincing = Verdict(1.0, 0.99, -0.01, -0.03, -0.002, 500)
    assert convincing.promoted


def test_a_worse_challenger_is_never_promoted():
    assert not Verdict(1.0, 1.10, 0.10, 0.05, 0.15, 500).promoted


# --------------------------------------------------------------------------
# Comparing two specs
# --------------------------------------------------------------------------


def test_the_validation_window_is_the_most_recent_rows_not_a_random_sample():
    # A random split trains on matches played after the ones it validates on.
    verdict = compare(rows(1200), challenger=ModelSpec(window=600))
    assert verdict is not None
    assert verdict.validation_rows == 240  # the last 20% of 1200


def test_too_little_data_is_no_comparison_rather_than_a_tie():
    # None, not a Verdict with delta 0. An absent comparison blocks promotion;
    # a zero delta would read as "we checked and they are equal".
    assert compare(rows(200), challenger=ModelSpec(window=100)) is None


def test_an_identical_spec_produces_no_meaningful_delta():
    verdict = compare(rows(1200), challenger=CHAMPION_SPEC)
    assert verdict is not None
    assert verdict.delta == pytest.approx(0.0, abs=1e-9)
    assert not verdict.promoted


def test_a_shorter_window_wins_when_the_regime_actually_changed():
    # The one case where forgetting is right: the relationship changes halfway
    # through, so a model keeping the old regime is fitting a world that
    # stopped existing.
    verdict = compare(rows(1600, drift=True), challenger=ModelSpec(window=400))
    assert verdict is not None
    assert verdict.delta < 0


def test_the_train_validation_divergence_is_measured():
    verdict = compare(rows(1200), challenger=ModelSpec(window=600))
    assert verdict is not None
    assert verdict.train_validation_divergence is not None


# --------------------------------------------------------------------------
# Specs describe themselves
# --------------------------------------------------------------------------


def test_a_spec_names_what_changed_rather_than_saying_something_changed():
    assert "window: None -> 3800" in ModelSpec(window=3800).differs_from(CHAMPION_SPEC)
    assert CHAMPION_SPEC.differs_from(CHAMPION_SPEC) == "nothing"


def test_the_version_string_says_what_the_model_is():
    # A hash would be unique and tell a reader nothing.
    v = version_of(ModelSpec(window=3800), "h2h", 7980, START)
    assert "roll3800" in v and "n7980" in v and "h2h" in v
    assert "exp" in version_of(CHAMPION_SPEC, "h2h", 7980, START)


def test_the_spec_serialises_stably_for_the_audit_trail():
    assert ModelSpec(window=3800).as_json() == ModelSpec(window=3800).as_json()
    assert ModelSpec(window=3800).as_json() != CHAMPION_SPEC.as_json()


# --------------------------------------------------------------------------
# Quarantine, retry, retirement
# --------------------------------------------------------------------------


class FakeConn:
    def __init__(self):
        self.versions = []
        self.suspects = []
        self.commits = 0

    def commit(self):
        self.commits += 1


class SpecConn:
    """A connection that answers exactly the one query `spec_for` runs."""

    def __init__(self, spec):
        self._spec = spec

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *_):
                return False

            def execute(self_inner, *_a, **_kw):
                return None

            def fetchone(self_inner):
                return None if conn._spec is None else (conn._spec,)

        return Cur()


def test_with_nothing_promoted_the_default_spec_drives_picks_and_says_so(monkeypatch):
    """None is "never graded", not "the default was chosen"."""
    monkeypatch.setattr(
        "better_bettor.champion.db.current_champion", lambda *_a: None
    )

    spec, version = champion.spec_for(SpecConn(None), "epl", "h2h")

    assert spec == champion.CHAMPION_SPEC
    assert version is None


def test_a_promoted_champion_is_what_predict_fits(monkeypatch):
    """`model_versions` was written by promotion and read by nothing.

    `db.current_champion` - whose own docstring says "the version currently
    driving picks" - had no caller anywhere in the package, so a promoted
    challenger was recorded as champion and the loop kept fitting the default.
    Nothing has ever been promoted, so nothing was mispredicted; the failure
    was one `--apply` away and would have looked like a change that happened.
    """
    monkeypatch.setattr(
        "better_bettor.champion.db.current_champion",
        lambda *_a: ("logreg-totals-roll2800", NOW, "beat champion"),
    )

    spec, version = champion.spec_for(
        SpecConn('{"window": 2800, "seed": 3, "calibrate": true}'), "la_liga", "totals"
    )

    assert spec == ModelSpec(window=2800, seed=3, calibrate=True)
    assert version == "logreg-totals-roll2800"


def test_a_champion_with_no_stored_spec_refuses_rather_than_assuming_the_default(
    monkeypatch,
):
    """Falling back to CHAMPION_SPEC would claim the promoted model WAS the
    default. An unreproducible champion is insufficient data (Section 2)."""
    monkeypatch.setattr(
        "better_bettor.champion.db.current_champion",
        lambda *_a: ("logreg-mystery", NOW, "beat champion"),
    )

    with pytest.raises(ValueError, match="no stored spec"):
        champion.spec_for(SpecConn(None), "epl", "h2h")


@pytest.fixture
def recording(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(
        "better_bettor.champion.db.load_training_matches",
        lambda _c, _lg, market_key="h2h": ([{"stub": True}], {}),
    )
    monkeypatch.setattr(
        "better_bettor.champion.build_features",
        lambda _m, _o, market="h2h": rows(1200),
    )
    monkeypatch.setattr(
        "better_bettor.champion.db.record_model_version",
        lambda _c, **kw: conn.versions.append(kw),
    )
    monkeypatch.setattr(
        "better_bettor.champion.db.record_overfit_suspect",
        lambda _c, **kw: conn.suspects.append(kw),
    )
    monkeypatch.setattr(
        "better_bettor.champion.db.count_quarantines", lambda _c, _l, _m, _ch: 0
    )
    return conn


def test_a_failed_challenger_is_quarantined_not_discarded(recording):
    outcome = retrain(
        recording, "epl", challenger_spec=ModelSpec(window=600), apply=True
    )
    assert not outcome.promoted
    assert len(recording.suspects) == 1
    assert recording.suspects[0]["outcome"] == "quarantined"
    assert recording.versions == [], "nothing was promoted"


def test_the_quarantine_entry_carries_what_section_10_asks_for(recording):
    retrain(recording, "epl", challenger_spec=ModelSpec(window=600), apply=True)
    entry = recording.suspects[0]
    for name in (
        "delta",
        "ci_low",
        "ci_high",
        "train_validation_divergence",
        "validation_rows",
        "changed",
        "attempt",
    ):
        assert name in entry, name
    assert entry["changed"] == "window: None -> 600"


def test_the_third_consecutive_failure_retires_it_and_says_so(recording, monkeypatch):
    monkeypatch.setattr(
        "better_bettor.champion.db.count_quarantines",
        lambda _c, _l, _m, _ch: MAX_CONSECUTIVE_FAILURES - 1,
    )
    outcome = retrain(
        recording, "epl", challenger_spec=ModelSpec(window=600), apply=True
    )
    assert outcome.retired
    assert recording.suspects[0]["outcome"] == "retired"
    # Retirement is a logged decision, not a silent drop.
    assert any(v["role"] == "retired" for v in recording.versions)


def test_a_second_attempt_is_a_new_row_not_an_overwrite(recording, monkeypatch):
    monkeypatch.setattr(
        "better_bettor.champion.db.count_quarantines", lambda _c, _l, _m, _ch: 1
    )
    outcome = retrain(
        recording, "epl", challenger_spec=ModelSpec(window=600), apply=True
    )
    # Each attempt is graded on a different, larger window, so they are separate
    # observations rather than revisions of one.
    assert outcome.attempt == 2
    assert recording.suspects[0]["attempt"] == 2


def test_nothing_is_written_unless_apply_is_asked_for(recording):
    retrain(recording, "epl", challenger_spec=ModelSpec(window=600))
    assert recording.suspects == []
    assert recording.versions == []
    assert recording.commits == 0


def test_an_empty_archive_makes_no_comparison_and_promotes_nothing(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(
        "better_bettor.champion.db.load_training_matches",
        lambda _c, _lg, market_key="h2h": ([], {}),
    )
    outcome = retrain(conn, "epl", challenger_spec=ModelSpec(window=600), apply=True)
    assert outcome.verdict is None
    assert not outcome.promoted
    assert "run backfill" in outcome.notes[0]


# --------------------------------------------------------------------------
# The review command
# --------------------------------------------------------------------------


def test_the_log_collapses_to_one_entry_per_challenger():
    reviews = review_suspects(
        [suspect(attempt=1), suspect(attempt=2, logged_at=START + timedelta(days=1))]
    )
    assert len(reviews) == 1
    assert reviews[0].attempts == 2


def test_a_large_divergence_reads_as_noise_fitting():
    r = review_suspects([suspect(train_validation_divergence=0.05)])[0]
    assert "noise-fitting" in r.verdict


def test_an_improvement_inside_its_error_bars_reads_as_needing_more_data():
    r = review_suspects([suspect(delta=-0.002, ci_low=-0.006, ci_high=0.002)])[0]
    assert "more data may settle it" in r.verdict


def test_a_tiny_validation_sample_reads_as_undecidable():
    r = review_suspects([suspect(validation_rows=50)])[0]
    assert "too little data" in r.verdict


def test_the_review_says_where_its_judgement_stops():
    # Section 10 wants real drift separated from noise-fitting, and only the
    # statistical half of that is a program's to do. Claiming the causal half
    # would put a confident label on a guess.
    text = render_review(review_suspects([suspect()]))
    assert "human's call" in text
    assert "statistical half" in text


def test_a_challenger_one_failure_from_retirement_is_flagged():
    r = review_suspects([suspect(attempt=MAX_CONSECUTIVE_FAILURES - 1)])[0]
    assert r.near_retirement
    assert "RETIRING NEXT" in render_review([r])


def test_an_empty_log_is_not_reported_as_a_clean_bill_of_health():
    text = render_review([])
    assert "empty" in text
    assert "not that none" in text


def test_the_review_orders_the_closest_to_retirement_first():
    # Two PROPOSALS, so they differ in `changed` - that is what identifies one
    # now, because the version string moves with the archive on every backfill.
    reviews = review_suspects(
        [
            suspect(attempt=1),
            suspect(changed="window: None -> 600", challenger="other", attempt=3),
        ]
    )
    assert reviews[0].challenger == "other"


def test_a_review_entry_reports_a_missing_divergence_as_missing():
    r = SuspectReview(
        league_key="epl",
        market_key="h2h",
        challenger="c",
        attempts=1,
        latest_delta=-0.001,
        latest_ci=(-0.004, 0.002),
        validation_rows=1500,
        divergence=None,
        changed="window",
    )
    assert "not recorded" in render_review([r])


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def test_a_quarantine_report_says_the_challenger_is_kept():
    text = render_retrain(held_outcome())
    assert "QUARANTINED" in text
    assert "Kept, not discarded" in text


def test_a_promotion_report_says_why_it_cleared():
    promoted = held_outcome(
        verdict=Verdict(1.0, 0.98, -0.02, -0.03, -0.01, 1500, 0.001), promoted=True
    )
    text = render_retrain(promoted)
    assert "PROMOTED" in text
    assert "larger than its own error bars" in text


def test_a_missing_comparison_is_not_reported_as_a_pass():
    text = render_retrain(
        RetrainOutcome(
            "epl", "h2h", None, False, "c", "ch", "nothing",
            notes=["not enough data"],
        )
    )
    assert "An absent result" in text
    assert "PROMOTED" not in text


def test_retirement_is_counted_by_what_changed_and_not_by_the_version_string(
    recording, monkeypatch
):
    """Section 10's retirement was structurally unreachable.

    `version_of` embeds the training archive's row count and end date -
    `logreg-totals-roll2800-n7827-through20260524` - and `cycle` backfills the
    current season on every tick, so both move daily. Counting quarantines by
    that string reset the tally to zero between any two archive refreshes:
    `attempt` was permanently 1, `retired` permanently False, and a nightly
    retrain would have retried a dead proposal forever, each run looking like
    its first. Three failures would have had to land between two backfills.

    What is stable across archive growth is what the challenger CHANGED, and
    it was already computed and already stored.
    """
    asked: list[str] = []

    def spy(_conn, _league, _market, key):
        asked.append(key)
        return 0

    monkeypatch.setattr("better_bettor.champion.db.count_quarantines", spy)
    retrain(recording, "epl", challenger_spec=ModelSpec(window=600), apply=True)

    assert asked == ["window: None -> 600"]
    assert not any("logreg-" in key for key in asked), (
        "the version string carries n and through, which move every backfill"
    )


def test_one_proposal_retried_across_archive_growth_is_one_review_not_several():
    """`review_suspects` says it collapses per challenger; its key prevented it.

    Its own docstring: "a challenger that failed three times is one thing to
    look at, not three." Keyed on the version string, three failures of one
    idea appeared as three ideas that had each failed once - and the review is
    where a human decides whether to keep pursuing it.
    """
    rows = [
        {
            "league_key": "la_liga",
            "market_key": "totals",
            "challenger": f"logreg-totals-roll2800-n{n}-through2026082{d}",
            "changed": "window: None -> 2800",
            "attempt": 1,
            "outcome": "quarantined",
            "logged_at": datetime(2026, 8, 20 + d, tzinfo=UTC),
            "delta": -0.002,
            "ci_low": -0.005,
            "ci_high": 0.001,
            "validation_rows": 1566,
            "train_validation_divergence": -0.004,
        }
        for d, n in ((1, 7800), (2, 7815), (3, 7827))
    ]

    reviews = review_suspects(rows)

    assert len(reviews) == 1, "three retries of one proposal are one proposal"
    assert reviews[0].attempts == 3
    # The newest version is the one named: the older two differ only in how
    # much archive they were fitted on.
    assert reviews[0].challenger.endswith("n7827-through20260823")


def test_a_window_change_reports_what_it_did_to_the_price_not_only_to_the_rows():
    """Every window experiment here is secretly a priced-era experiment.

    The archive's results start in 2005 and its prices in 2012 (h2h) or 2019
    (totals), so shortening the window necessarily raises the share of rows
    that carry a price. Measured on la_liga totals 2026-08-28 it is stronger
    than "partly": expanding trains on 1098 priced rows of 6270 and the 2800
    window on the SAME 1098 of 2800. The shorter window adds no price
    information at all - it only removes rows that have none.

    So `changed  window: None -> 2800` is true and names the wrong mechanism,
    on the report where a human decides whether to keep pursuing the idea.
    """
    verdict = champion.Verdict(
        champion_loss=0.68,
        challenger_loss=0.68,
        delta=-0.002,
        ci_low=-0.005,
        ci_high=0.001,
        validation_rows=1568,
        champion_priced=(6270, 1098),
        challenger_priced=(2800, 1098),
    )

    note = "\n".join(champion.price_coverage_note(verdict))

    assert "champion 1098/6270 (18%)" in note
    assert "challenger 1098/2800 (39%)" in note
    assert "SAME priced rows in both" in note


def test_a_change_that_moved_no_window_says_nothing_about_price_coverage():
    """Silent when the two specs saw the same rows, which is every other change.

    A parenthesis on every seed or calibration change is the noise that makes
    a report nobody reads, and this one has an actionable line to lose.
    """
    verdict = champion.Verdict(
        champion_loss=0.68,
        challenger_loss=0.68,
        delta=0.0,
        ci_low=-0.001,
        ci_high=0.001,
        validation_rows=1568,
        champion_priced=(6270, 1098),
        challenger_priced=(6270, 1098),
    )

    assert champion.price_coverage_note(verdict) == []


def test_a_market_with_no_price_column_reports_unmeasured_rather_than_zero():
    """Absent is not zero, the rule this codebase applies everywhere else."""
    verdict = champion.Verdict(
        champion_loss=0.68,
        challenger_loss=0.68,
        delta=0.0,
        ci_low=-0.001,
        ci_high=0.001,
        validation_rows=10,
    )

    assert champion.price_coverage_note(verdict) == []
