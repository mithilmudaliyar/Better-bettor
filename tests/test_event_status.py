"""Section 12's void state, which was built, tested, and unreachable.

`settle.VOID_STATUSES` matches a fixture status of postponed, abandoned or
cancelled. `Event` had no status field, so no connector could carry one, so
`upsert_events` never wrote the column and every one of the 312 stored events
sat at the schema default:

    events.status: [('scheduled', 312)]

A prediction on a postponed match therefore never settled and never voided. It
stayed pending forever - and in Phase B its stake leaves the bankroll when the
bet is struck and never comes back, so the bankroll is permanently debited for
a match that will never be played.

The field exists because cloudbet already ships it. Found by reading stored
`raw_payloads` rather than by making a request: `events[].status`, and every
one of the 18 events in the newest competition document said `TRADING`.
the-odds-api and football-data ship no event status at all.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from better_bettor.canonical import EVENT_STATUSES, canonical_status
from better_bettor.models import Event, EventStatus, Provenance, SourceKind
from better_bettor.settle import VOID_STATUSES
from better_bettor.validation import Reason, validate_events

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def _event(**over):
    base = dict(
        event_key="epl:2026-08-29:arsenal:chelsea",
        sport_key="soccer",
        league_key="epl",
        home_team="Arsenal",
        away_team="Chelsea",
        commence_time=NOW,
        provenance=Provenance(
            provider="cloudbet",
            kind=SourceKind.ODDS,
            ingested_at=NOW,
        ),
    )
    return Event(**{**base, **over})


def test_every_status_the_model_allows_is_one_the_table_accepts():
    """One vocabulary, not two that agree by comment.

    `events.status` has a CHECK constraint listing six values. An enum here
    that drifted from it would fail at the INSERT, on a postponement, at the
    one moment the path finally mattered.
    """
    schema = (
        __import__("pathlib")
        .Path("src/better_bettor/storage/schema.sql")
        .read_text(encoding="utf-8")
    )
    for status in EventStatus:
        assert f"'{status.value}'" in schema, status


def test_the_void_statuses_settle_reads_are_ones_an_event_can_actually_hold():
    """The two ends of the path, which had never been connected."""
    for status in VOID_STATUSES:
        assert status in {s.value for s in EventStatus}, status


def test_an_unrecognised_provider_status_is_reported_and_never_guessed():
    """A void returns the stake, so voiding on a guess pays money out on one.

    `canonical.EVENT_STATUSES` lists only values seen in a real payload, so the
    first postponement cloudbet ships does not translate - and it must arrive
    LOUDLY, because the quiet alternative is exactly the state this path was
    already in.
    """
    assert canonical_status("POSTPONED") is None, (
        "not yet observed, so not yet mapped - the module's standing rule"
    )

    unknown = _event(provider_status="POSTPONED")
    result = validate_events([unknown], now=NOW)

    # Flagged, NOT rejected: the fixture and its prices are fine, and what is
    # unknown is only whether the match is still on.
    assert result.accepted == [unknown]
    assert len(result.issues) == 1
    assert result.issues[0].reason is Reason.STRUCTURAL_CHECK_FAILED
    assert "does not translate" in result.issues[0].detail
    assert unknown.status is EventStatus.SCHEDULED


def test_a_status_that_translates_raises_no_issue():
    known = _event(provider_status="TRADING", status=canonical_status("TRADING"))
    assert known.status is EventStatus.SCHEDULED
    assert validate_events([known], now=NOW).issues == []


def test_an_event_with_no_provider_status_is_not_an_untranslatable_one():
    """the-odds-api and football-data ship none. Absent is not unrecognised,
    and reporting it as such would put a finding on every event they supply."""
    assert validate_events([_event()], now=NOW).issues == []


@pytest.mark.parametrize("raw", sorted(EVENT_STATUSES))
def test_every_mapping_points_at_a_real_status(raw):
    assert isinstance(EVENT_STATUSES[raw], EventStatus)
