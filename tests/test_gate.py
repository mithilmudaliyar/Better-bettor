"""The Section 19 promotion gate (Phase B -> C, and back).

This is the last check before a market is called handoff-eligible, so the tests
here are about the ways it could wrongly say yes. Three matter most: an
unmeasured criterion must never pass, the multiple-comparisons correction must
come from what was searched rather than from a flag someone remembered, and the
gate must run in both directions.
"""

from types import SimpleNamespace

import pytest

from better_bettor import gate
from better_bettor.features import MARKETS
from better_bettor.gate import (
    DEFAULT_GATE_CRITERIA,
    BetLedger,
    Criterion,
    GateAssessment,
    GateCriteria,
    apply,
    assess,
    family_size_for,
    ledger_from,
    render,
    summary_panel,
)
from better_bettor.paper import Phase
from better_bettor.registry import load_registry


def bet(*, stake=1.0, returned=2.0, result="won", event="epl:0001"):
    return {
        "stake": stake,
        "returned": returned,
        "result": result,
        "event_key": event,
    }


def ledger(
    *,
    bets=500,
    events=200,
    staked=500.0,
    profit=40.0,
    profit_sq=400.0,
    drawdown=0.10,
):
    return BetLedger(
        bets=bets,
        distinct_events=events,
        staked=staked,
        profit=profit,
        profit_sq=profit_sq,
        max_drawdown=drawdown,
    )


def graded(led=None, **kwargs):
    """A passing assessment unless a keyword says otherwise."""
    defaults = dict(
        league_key="epl",
        market_key="h2h",
        clv_measurable=True,
        family_size=1,
        clv_beat_rate=0.55,
        clv_interval=(0.001, 0.01),
        clv_covers_vig=True,
    )
    return assess(led or ledger(), **{**defaults, **kwargs})


# --------------------------------------------------------------------------
# The ledger
# --------------------------------------------------------------------------


def test_zero_stake_phase_a_rows_are_not_counted_as_bets():
    # Phase A logs every outcome at stake 0. Those are observations, not
    # wagers, and counting them would let a market reach the sample minimum
    # without ever having risked anything.
    rows = [bet(stake=0.0, returned=0.0) for _ in range(100)] + [bet() for _ in range(3)]
    assert ledger_from(rows).bets == 3


def test_voids_are_not_counted_as_resolved_wagers():
    rows = [bet(result="void", returned=1.0) for _ in range(10)] + [bet()]
    assert ledger_from(rows).bets == 1


def test_distinct_events_are_counted_separately_from_bets():
    # Section 19's correlation-aware counting: twenty bets on one match is one
    # observation of that match, not twenty.
    rows = [bet(event="epl:0001") for _ in range(20)]
    led = ledger_from(rows)
    assert led.bets == 20
    assert led.distinct_events == 1


def test_profit_and_stake_come_from_the_staked_rows_only():
    rows = [
        bet(stake=1.0, returned=3.0),
        bet(stake=1.0, returned=0.0),
        bet(stake=0.0, returned=0.0),
    ]
    led = ledger_from(rows)
    assert led.staked == 2.0
    assert led.profit == pytest.approx(1.0)
    assert led.roi == pytest.approx(0.5)


def test_roi_is_none_rather_than_zero_when_nothing_was_staked():
    led = ledger_from([bet(stake=0.0, returned=0.0)])
    assert led.roi is None
    assert led.roi_interval(1) is None


# --------------------------------------------------------------------------
# Drawdown
# --------------------------------------------------------------------------


def test_a_curve_that_never_rises_has_no_measurable_drawdown():
    # Losing from the first bet onward: there is no peak to fall from. Calling
    # that 0.0 would rank the worst possible equity curve as the safest.
    rows = [bet(stake=1.0, returned=0.0, result="lost") for _ in range(10)]
    assert ledger_from(rows).max_drawdown is None


def test_drawdown_is_measured_from_the_peak_the_curve_reached():
    # +3 to a peak of 3, then three losses down to 0: a full fall from peak.
    rows = [bet(stake=1.0, returned=4.0)] + [
        bet(stake=1.0, returned=0.0, result="lost") for _ in range(3)
    ]
    assert ledger_from(rows).max_drawdown == pytest.approx(1.0)


def test_an_unmeasurable_drawdown_blocks_rather_than_passes():
    held = graded(ledger(drawdown=None))
    assert not held.passed
    names = [c.name for c in held.blockers]
    assert "drawdown" in names
    assert next(c for c in held.criteria if c.name == "drawdown").met is None


def test_a_deep_drawdown_fails_even_with_a_positive_mean():
    assert not graded(ledger(drawdown=0.90)).passed


# --------------------------------------------------------------------------
# The interval, and the search that produced it
# --------------------------------------------------------------------------


def test_the_roi_interval_comes_from_per_bet_spread_not_the_aggregate():
    # Same total profit, wildly different per-bet spread. An interval computed
    # from the aggregate would report these two as identical - which is the bug
    # that once printed EPL as [-0.20%, -0.03%].
    tight = ledger(profit=40.0, profit_sq=60.0)
    wild = ledger(profit=40.0, profit_sq=5000.0)
    tight_low, tight_high = tight.roi_interval(1)
    wild_low, wild_high = wild.roi_interval(1)
    assert (wild_high - wild_low) > (tight_high - tight_low)


def test_correcting_for_the_family_widens_the_roi_interval():
    led = ledger()
    one = led.roi_interval(1)
    many = led.roi_interval(18)
    assert many[0] < one[0] and many[1] > one[1]


def test_an_interval_that_excludes_zero_on_the_losing_side_is_a_failure():
    losing = ledger(profit=-60.0, profit_sq=200.0)
    roi = next(c for c in graded(losing).criteria if c.name == "roi")
    assert roi.met is False
    assert "NEGATIVE" in roi.detail


def test_an_interval_including_zero_is_not_evidence_of_an_edge():
    marginal = ledger(profit=1.0, profit_sq=5000.0)
    roi = next(c for c in graded(marginal).criteria if c.name == "roi")
    assert roi.met is False
    assert "includes zero" in roi.detail


def test_a_correction_large_enough_turns_a_pass_into_a_hold():
    # The Ligue 1 lesson, applied to the gate: the same numbers pass at
    # family_size 1 and must not at the family size actually searched.
    led = ledger(profit=40.0, profit_sq=300.0)
    assert graded(led, family_size=1).passed
    assert not graded(led, family_size=200).passed


def test_the_family_size_is_reported_so_it_cannot_be_silently_one():
    roi = next(c for c in graded(family_size=18).criteria if c.name == "roi")
    assert "corrected for 18 searched" in roi.detail


# --------------------------------------------------------------------------
# CLV: measurable, unmeasurable, and never waived
# --------------------------------------------------------------------------


def test_an_unmeasured_clv_blocks_and_is_not_treated_as_passed():
    held = graded(clv_interval=None)
    assert not held.passed
    clv = next(c for c in held.criteria if c.name == "clv")
    assert clv.met is None
    assert "never treat an unmeasured CLV as a passed one" in clv.detail


def test_a_real_drift_that_does_not_cover_the_vig_fails():
    # La Liga, League One and the Championship all look like this: an interval
    # excluding zero, a beat rate above half, and a drift several times smaller
    # than the spread it was taken across.
    held = graded(
        clv_interval=(0.00147, 0.00359), clv_beat_rate=0.555, clv_covers_vig=False
    )
    assert not held.passed
    vig = next(c for c in held.criteria if c.name == "clv_covers_vig")
    assert vig.met is False
    assert "still loses money" in vig.detail
    # And the significance check passed, so the failure is specifically the vig.
    assert next(c for c in held.criteria if c.name == "clv_significant").met is True


def test_an_unmeasured_vig_blocks_rather_than_passing():
    held = graded(clv_covers_vig=None)
    assert not held.passed
    assert next(c for c in held.criteria if c.name == "clv_covers_vig").met is None


def test_a_drift_interval_including_zero_is_not_closing_line_value():
    held = graded(clv_interval=(-0.001, 0.004))
    assert not held.passed
    assert next(c for c in held.criteria if c.name == "clv_significant").met is False


def test_a_beat_rate_at_a_coin_flip_does_not_clear_the_bar():
    held = graded(clv_beat_rate=0.50)
    assert not held.passed
    assert next(c for c in held.criteria if c.name == "clv_beat_rate").met is False


def test_a_market_without_a_closing_line_gets_a_stricter_bar_not_a_waiver():
    # 500 bets clears the CLV-measurable minimum and must NOT clear the
    # substitute one, or "unmeasurable" would be the easier path.
    led = ledger(bets=500, events=200)
    assert graded(led, clv_measurable=True).passed

    substitute = graded(led, clv_measurable=False)
    assert not substitute.passed
    unmet = {c.name for c in substitute.blockers}
    assert "min_settled_bets" in unmet
    assert "min_distinct_events" in unmet
    # The CLV criterion itself is satisfied by the substitute, and says so.
    clv = next(c for c in substitute.criteria if c.name == "clv")
    assert clv.met is True
    assert "stricter substitute bar" in clv.detail


def test_the_substitute_bar_is_genuinely_stricter_on_every_axis():
    c = DEFAULT_GATE_CRITERIA
    assert c.unmeasurable_min_settled_bets > c.min_settled_bets
    assert c.unmeasurable_min_distinct_events > c.min_distinct_events
    # A smaller alpha is a higher significance bar.
    assert c.unmeasurable_family_alpha < 0.05


def test_a_market_with_no_closing_line_can_still_pass_on_the_stricter_bar():
    # Section 19 is explicit that the micro-markets Section 6 is built around
    # must not be stuck in Phase B forever. The substitute bar has to be
    # passable, only harder.
    big = ledger(bets=1200, events=500, staked=1200.0, profit=96.0, profit_sq=900.0)
    assert graded(big, clv_measurable=False).passed


# --------------------------------------------------------------------------
# Sample size
# --------------------------------------------------------------------------


def test_enough_bets_across_too_few_matches_does_not_clear_the_sample_bar():
    # 500 bets over 20 matches is not 500 independent observations.
    held = graded(ledger(bets=500, events=20))
    assert not held.passed
    assert "min_distinct_events" in {c.name for c in held.blockers}


def test_thresholds_are_configurable_in_one_place():
    lenient = GateCriteria(min_settled_bets=10, min_distinct_events=5)
    assert assess(
        ledger(bets=12, events=6),
        league_key="epl",
        market_key="h2h",
        clv_measurable=True,
        family_size=1,
        clv_beat_rate=0.55,
        clv_interval=(0.001, 0.01),
        clv_covers_vig=True,
        criteria=lenient,
    ).passed


def test_an_assessment_with_no_criteria_never_passes():
    empty = GateAssessment(
        league_key="epl",
        market_key="h2h",
        clv_measurable=True,
        family_size=1,
        criteria=(),
    )
    assert not empty.passed


# --------------------------------------------------------------------------
# The family size the gate counts for itself
# --------------------------------------------------------------------------


def test_the_family_size_is_the_whole_search_space_not_what_was_run():
    # Every registered league times every market the pipeline models. Counting
    # only the combinations that happen to have been run would understate it,
    # because a search that was tried and abandoned still makes the survivor
    # less surprising.
    registry = load_registry()
    assert family_size_for(registry) == len(registry.leagues) * len(MARKETS)
    # Nine leagues and two markets is the eighteen the backtest table names.
    assert family_size_for(registry) >= 18


def test_the_gate_never_corrects_for_less_than_one_test():
    empty = SimpleNamespace(leagues={})
    assert family_size_for(empty) == 1


# --------------------------------------------------------------------------
# Both directions
# --------------------------------------------------------------------------


class FakeConn:
    """Records what would have been written, so the phase transitions can be
    tested without a database."""

    def __init__(self):
        self.recorded: list[tuple[str, str]] = []
        self.commits = 0

    def commit(self):
        self.commits += 1


@pytest.fixture
def recording(monkeypatch):
    conn = FakeConn()

    def record_phase(_conn, *, league_key, market_key, phase, reason):
        conn.recorded.append((phase, reason))

    monkeypatch.setattr("better_bettor.gate.db.record_phase", record_phase)
    return conn


def test_a_pass_promotes_b_to_c(recording):
    assert apply(recording, graded(), Phase.PAPER) is not None
    assert [phase for phase, _ in recording.recorded] == [Phase.HANDOFF.value]
    assert recording.commits == 1


def test_a_fail_demotes_c_back_to_b(recording):
    # The gate runs in both directions. Without this, a one-time pass is a
    # permanent licence and Phase C becomes a state the system cannot leave.
    recorded = apply(recording, graded(clv_covers_vig=False), Phase.HANDOFF)
    assert recorded is not None
    assert "DEMOTED" in recorded
    assert [phase for phase, _ in recording.recorded] == [Phase.PAPER.value]


def test_a_failing_market_already_in_b_is_left_alone(recording):
    assert apply(recording, graded(clv_covers_vig=False), Phase.PAPER) is None
    assert recording.recorded == []


def test_a_passing_market_already_in_c_is_not_re_promoted(recording):
    assert apply(recording, graded(), Phase.HANDOFF) is None
    assert recording.recorded == []


def test_phase_a_is_never_jumped_straight_to_c(recording):
    # A -> B is graded on calibration, which this gate does not measure.
    assert apply(recording, graded(), Phase.OBSERVE) is None
    assert recording.recorded == []


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def test_a_pass_still_says_it_places_no_bet():
    text = render(graded(), phase=Phase.PAPER)
    assert "VERDICT: PASS" in text
    assert "manual arm step" in text


def test_a_hold_names_what_blocked_it():
    text = render(graded(clv_covers_vig=False), phase=Phase.PAPER)
    assert "VERDICT: HELD" in text
    assert "still loses money" in text
    assert "manual arm step" not in text


def test_the_reason_lists_only_the_blockers_when_held():
    held = graded(ledger(bets=10, events=5), clv_covers_vig=False)
    assert "held below Section 19" in held.reason
    assert "10/400 settled bets" in held.reason


def test_the_two_sample_windows_are_named_rather_than_implied():
    # CLV comes from the historical archive and every other criterion from the
    # live paper ledger. Printing them in one block without saying so would
    # imply a single sample period that does not exist.
    text = render(
        graded(),
        phase=Phase.PAPER,
        clv_window="archive, 15270 outcomes over 7980 matches, walk-forward",
        ledger_window="the live paper ledger",
    )
    assert "CLV measured on     archive, 15270 outcomes" in text
    assert "everything else on  the live paper ledger" in text


def test_a_report_without_windows_does_not_invent_them():
    text = render(graded(), phase=Phase.PAPER)
    assert "CLV measured on" not in text


def test_skipping_the_clv_measurement_blocks_rather_than_waives():
    # `--skip-clv` exists because measuring it trains models. Skipping must
    # leave the criterion unmeasured, and unmeasured blocks.
    held = graded(clv_interval=None)
    text = render(held, clv_window=None, ledger_window="the live paper ledger")
    assert not held.passed
    assert "CLV measured on     not measured" in text


def test_an_unmeasured_criterion_renders_differently_from_a_failed_one():
    text = render(
        GateAssessment(
            league_key="epl",
            market_key="h2h",
            clv_measurable=True,
            family_size=1,
            criteria=(
                Criterion("measured_fail", False, "failed"),
                Criterion("not_measured", None, "unknown"),
            ),
        )
    )
    assert "FAIL" in text
    # The unmeasured one must not print as FAIL, or a data gap reads as a
    # model verdict.
    assert text.count("FAIL") == 1


# --------------------------------------------------------------------------
# Section 23 item 7: the four metrics visible PER MARKET, in one view
# --------------------------------------------------------------------------


def test_the_summary_shows_one_row_per_market_with_all_four_metrics():
    panel = summary_panel(
        [graded(market_key="h2h"), graded(market_key="totals")],
        phases={("epl", "h2h"): Phase.PAPER, ("epl", "totals"): Phase.PAPER},
    )

    assert "epl/h2h" in panel
    assert "epl/totals" in panel
    for column in ("bets", "ROI CI", "drawdn", "CLV", "verdict"):
        assert column in panel


def test_the_summary_verdict_agrees_with_the_gate_it_summarises():
    """Composed, never recomputed. A summary that graded markets its own way
    would eventually disagree with the gate that promotes on them, and then the
    interesting question is which one is lying."""
    passing = graded()
    failing = graded(ledger(bets=3))

    assert passing.passed and not failing.passed
    panel = summary_panel([passing, failing])

    assert panel.count("PASS") == 1
    assert panel.count("HELD") == 1


def test_an_unmeasured_clv_shows_as_unknown_rather_than_absent():
    """Two different claims. Absent says the gate does not check this; unknown
    says it does and is still waiting. Only the second is a reason to go and
    run something.

    They also arrive under different criterion names - `clv_significant` once
    an interval exists, plain `clv` when it does not - so a summary looking for
    only the first renders the unmeasured case as absent.
    """
    unmeasured = graded(clv_interval=None, clv_beat_rate=None, clv_covers_vig=None)

    panel = summary_panel([unmeasured])

    assert "? n/a" in panel
    assert ". " not in panel.split("verdict")[1]


def test_the_summary_says_when_it_did_not_measure_clv():
    """A CLV column of `??` with no explanation reads as a data fault rather
    than as a cost this view declined to pay."""
    panel = summary_panel([graded()], clv_measured=False)

    assert "NOT measured in this view" in panel
    assert "at most as" in panel  # never more permissive than the real gate


def test_a_summary_with_no_markets_says_so_rather_than_rendering_an_empty_table():
    assert "No market has been observed yet" in summary_panel([])


# --------------------------------------------------------------------------
# The report must not contradict itself about one measurement
# --------------------------------------------------------------------------


def _vig_reason(low, high, *, covers_vig, beat_rate=0.52):
    criteria = gate._clv_criteria(
        interval=(low, high),
        beat_rate=beat_rate,
        covers_vig=covers_vig,
        criteria=gate.GateCriteria(),
    )
    return next(c.detail for c in criteria if c.name == "clv_covers_vig")


def test_an_unestablished_drift_is_not_described_as_real():
    """EPL printed both of these two lines apart, about one measurement:

        [FAIL] clv_significant  CLV drift CI [-0.00062, +0.00136] - not
                                significantly positive
        [FAIL] clv_covers_vig   the drift is REAL but smaller than the vig

    The second was written for the leagues where the drift IS established. Read
    where it is not, it hands a reader the exact false positive the gate exists
    to refuse.
    """
    reason = _vig_reason(-0.00062, +0.00136, covers_vig=False)

    assert "REAL" not in reason
    assert "includes zero" in reason


def test_an_established_drift_still_says_so():
    """The claim is earned when the interval excludes zero, and is kept."""
    reason = _vig_reason(+0.00147, +0.00359, covers_vig=False)

    assert "REAL" in reason


def test_either_spelling_still_fails_the_criterion():
    """Only the explanation changes. A drift under the vig never promotes."""
    for low, high in ((-0.00062, +0.00136), (+0.00147, +0.00359)):
        criteria = gate._clv_criteria(
            interval=(low, high),
            beat_rate=0.52,
            covers_vig=False,
            criteria=gate.GateCriteria(),
        )
        vig = next(c for c in criteria if c.name == "clv_covers_vig")
        assert vig.met is False


def test_the_gate_reports_the_clv_interval_in_the_same_unit_clv_does():
    """One number, two readers, and they must not print it two ways.

    `clv` renders the drift interval in probability points; the gate had its
    own `:+.5f` and printed the raw probability. Both are Section 19 on the
    same measurement, side by side in `dashboard`, and this module's whole
    reason for composing rather than recomputing is that a second arithmetic
    eventually disagrees with the first.
    """
    criteria = gate._clv_criteria(
        0.52, (-0.00059, 0.00139), False, gate.GateCriteria()
    )
    reason = next(c.detail for c in criteria if c.name == "clv_significant")

    assert "-0.059pp" in reason
    assert "+0.139pp" in reason
    assert "0.00059" not in reason
