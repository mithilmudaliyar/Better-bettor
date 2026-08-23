"""Reconciling stored events against the current registry (Sections 4, 5, 22).

The distinction these tests exist to protect is between a split that is
happening NOW (a code bug — deleting it removes the evidence and it comes
straight back) and residue from before the registry was corrected (safe to
quarantine). Getting that backwards is how a cleanup hides a live defect.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.reconcile import Superseded, _in_latest_tick, rebuild_key, render
from better_bettor.registry import load_registry

NOW = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
REGISTRY = load_registry()


def superseded(key, rebuilt="epl:2026-08-23:a:b", *, quotes=10, live=False, last=NOW):
    return Superseded(
        event_key=key, rebuilt_key=rebuilt, home_team="A", away_team="B",
        commence_time=NOW, quotes=quotes, last_quote=last,
        reason="team alias resolves to a different canonical name", is_live=live,
    )


def test_a_key_built_from_canonical_names_rebuilds_to_itself():
    key = rebuild_key("epl", "AFC Bournemouth", "Everton", NOW, REGISTRY)
    assert rebuild_key("epl", "AFC Bournemouth", "Everton", NOW, REGISTRY) == key
    assert key == "epl:2026-08-23:afcbournemouth:everton"


def test_a_key_built_from_an_alias_rebuilds_to_the_canonical_one():
    """This is the whole detection: the stored row says 'Bournemouth', the
    registry now says that means 'AFC Bournemouth', so the stored key is not
    the key this fixture would be given today."""
    assert (
        rebuild_key("epl", "Bournemouth", "Everton", NOW, REGISTRY)
        == "epl:2026-08-23:afcbournemouth:everton"
    )
    assert (
        rebuild_key("epl", "Brighton & Hove Albion", "Everton", NOW, REGISTRY)
        == "epl:2026-08-23:brightonandhovealbion:everton"
    )


def test_liveness_is_measured_against_the_newest_tick_not_the_wall_clock():
    latest = NOW
    assert _in_latest_tick(NOW - timedelta(minutes=5), latest) is True
    assert _in_latest_tick(NOW - timedelta(hours=20), latest) is False


def test_a_row_from_yesterday_is_not_live_even_inside_a_24_hour_window():
    """The bug this pins: 'written in the last 24 hours' called yesterday's test
    rows a live split purely because the session was still inside the window."""
    latest = NOW
    yesterday_evening = NOW - timedelta(hours=19, minutes=33)
    assert _in_latest_tick(yesterday_evening, latest) is False


def test_a_key_with_no_quotes_at_all_is_not_live():
    assert _in_latest_tick(None, NOW) is False
    assert _in_latest_tick(NOW, None) is False


def test_a_live_split_is_reported_as_a_code_bug_not_as_residue():
    output = render("epl", [superseded("epl:x:y", live=True)], [])
    assert "STILL RECEIVING QUOTES" in output
    assert "the ingestion path is writing" in output
    assert "Residue" not in output


def test_residue_is_reported_separately_from_a_live_split():
    output = render("epl", [superseded("epl:x:y", live=False)], [])
    assert "Residue from before the registry was corrected" in output
    assert "STILL RECEIVING QUOTES" not in output


def test_a_clean_database_says_so_rather_than_printing_an_empty_list():
    assert "Nothing to reconcile" in render("epl", [], [])


def test_synthetic_rows_are_counted_by_their_quotes_not_their_groups():
    output = render("epl", [], [superseded("ek-1", quotes=3000), superseded("ek-2", quotes=350)])
    assert "3350 quote(s) total" in output


@pytest.mark.parametrize("name", ["Nott'm Forest", "Wolves", "Man Utd", "QPR"])
def test_every_registered_alias_rebuilds_to_its_canonical_key(name):
    league = REGISTRY.league("epl")
    canonical = league.canonical_team(name)
    assert canonical != name, f"{name} should resolve to a canonical spelling"
    assert (
        rebuild_key("epl", name, "Everton", NOW, REGISTRY)
        == rebuild_key("epl", canonical, "Everton", NOW, REGISTRY)
    )
