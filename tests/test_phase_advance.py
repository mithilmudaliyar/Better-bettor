"""`status.advance`, which turns on staking, and which had no test.

This is the A -> B transition. Phase A stakes zero by construction; Phase B is
active paper betting, so this one function is where the first money-shaped
decision in the system's life gets made. CLAUDE.md projects the first market
reaching it around the start of October 2026, and it has never run.

Three things it must do and one it must not, all easy to lose in a refactor and
none observable until the day it fires.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.paper import DEFAULT_PHASE_CRITERIA, Phase, assess_phase_a
from better_bettor.status import MarketStatus, advance

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


class _Conn:
    """Records the phase transitions written, and nothing else."""

    def __init__(self) -> None:
        self.recorded: list[dict] = []
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def conn(monkeypatch):
    from better_bettor import status as status_module

    connection = _Conn()
    monkeypatch.setattr(
        status_module.db,
        "record_phase",
        lambda _c, **kw: connection.recorded.append(kw),
    )
    return connection


def _status(**over) -> MarketStatus:
    started = over.pop("started_at", NOW - timedelta(days=30))
    resolved = over.pop("resolved", DEFAULT_PHASE_CRITERIA.min_resolved)
    calibration = over.pop("calibration_error", 0.01)
    base = dict(
        league_key="epl",
        market_key="h2h",
        phase=Phase.OBSERVE,
        entered_at=started,
        settled=resolved,
        staked_bets=0,
        hit_rate=0.5,
        roi=None,
        calibration_error=calibration,
        calibration_error_latest=calibration,
        bankroll=1000.0,
        assessment=assess_phase_a(
            started_at=started,
            now=NOW,
            resolved=resolved,
            calibration_error=calibration,
        ),
        progress=1.0,
    )
    return MarketStatus(**{**base, **over})


def test_a_market_that_has_cleared_every_bar_moves_to_phase_b(conn):
    ready = _status()
    assert ready.assessment.ready, "the fixture must actually be ready"

    reason = advance(conn, ready)

    assert reason == ready.assessment.reason
    assert len(conn.recorded) == 1
    assert conn.recorded[0]["phase"] == Phase.PAPER.value
    assert conn.recorded[0]["league_key"] == "epl"
    assert conn.recorded[0]["market_key"] == "h2h"
    # The transition is a row, and an uncommitted row is not a transition.
    assert conn.commits == 1


def test_the_recorded_reason_is_the_assessment_and_not_a_restatement_of_it(conn):
    """Section 22: the log has to say why, in the words the check used.

    A separate sentence composed here would drift from the criteria it claims
    to summarise, and the phase log is the only place anyone can later ask what
    the bars were on the day a market was promoted.
    """
    ready = _status()
    advance(conn, ready)
    assert conn.recorded[0]["reason"] == ready.assessment.reason


@pytest.mark.parametrize(
    ("label", "over"),
    [
        ("too few resolved", {"resolved": DEFAULT_PHASE_CRITERIA.min_resolved - 1}),
        ("not enough days", {"started_at": NOW - timedelta(days=1)}),
        ("calibration too far off", {"calibration_error": 0.5}),
    ],
)
def test_a_market_short_of_any_bar_does_not_move(conn, label, over):
    held = _status(**over)
    assert not held.assessment.ready, label
    assert advance(conn, held) is None
    assert conn.recorded == [], label
    assert conn.commits == 0, "nothing changed, so nothing is committed"


def test_advance_never_promotes_past_phase_b(conn):
    """B -> C is Section 19's gate, graded on CLV and an interval excluding
    zero, and it is not this function's decision to make.

    A market already in B whose Phase A bars still read as cleared must not be
    walked forward from here - the whole reason the gate is a separate module
    is that these are different questions with different evidence.
    """
    already = _status(phase=Phase.PAPER)
    assert already.assessment.ready, "the bars are cleared; the phase is not A"

    assert advance(conn, already) is None
    assert conn.recorded == []

    handoff = _status(phase=Phase.HANDOFF)
    assert advance(conn, handoff) is None
    assert conn.recorded == []


def test_an_unmeasurable_calibration_holds_the_market_rather_than_passing_it(conn):
    """None is not a pass, for the reason `Criterion.met` already carries.

    Calibration cannot be computed from zero resolved predictions, and a market
    with no evidence must not walk into the phase that stakes money because the
    check could not be run.
    """
    unknown = _status(resolved=0, calibration_error=None)
    assert not unknown.assessment.ready
    assert advance(conn, unknown) is None
    assert conn.recorded == []
