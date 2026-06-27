"""Section 4 trust layer.

The rule under test throughout: a failure to observe must never collapse into
an observation of nothing.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor.models import Event, OddsQuote, Provenance, SourceKind
from better_bettor.validation import (
    Reason,
    check_price_shift,
    scrape_failure,
    validate_events,
    validate_quotes,
)

NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)
PROV = Provenance(provider="cloudbet", kind=SourceKind.ODDS, ingested_at=NOW)


def quote(**over):
    base = dict(
        event_key="ek",
        market_key="h2h",
        outcome_name="Home",
        decimal_odds=2.0,
        bookmaker_key="cloudbet",
        observed_at=NOW,
        provenance=PROV,
    )
    return OddsQuote(**{**base, **over})


def event(**over):
    base = dict(
        event_key="ek",
        sport_key="soccer_epl",
        league_key="epl",
        home_team="Hull City",
        away_team="Manchester United",
        commence_time=NOW + timedelta(hours=2),
        provenance=PROV,
    )
    return Event(**{**base, **over})


def test_fresh_quotes_pass():
    result = validate_quotes([quote(source_updated_at=NOW - timedelta(seconds=30))], now=NOW)
    assert len(result.accepted) == 1
    assert not result.has_issues


def test_stale_price_is_held_back_with_a_reason():
    # Section 22 freshness: simulating a bet against a price that had already
    # moved means simulating a bet that was never available.
    result = validate_quotes([quote(source_updated_at=NOW - timedelta(hours=3))], now=NOW)
    assert result.accepted == []
    assert result.issues[0].reason is Reason.STALE


def test_rejection_is_never_silent():
    """The core Section 4 guarantee: a caller cannot mistake a rejected batch
    for an empty one, because issues are always returned alongside."""
    result = validate_quotes([quote(source_updated_at=NOW - timedelta(days=1))], now=NOW)
    assert result.accepted == [] and result.has_issues


def test_future_timestamp_is_flagged_as_a_sanity_breach():
    result = validate_quotes([quote(observed_at=NOW + timedelta(hours=1))], now=NOW)
    assert result.issues[0].reason is Reason.SANITY_BOUND


def test_quotes_without_a_source_timestamp_are_not_penalised():
    # Cloudbet does not stamp per-selection update times; absence of the field
    # is not evidence of staleness.
    result = validate_quotes([quote(source_updated_at=None)], now=NOW)
    assert len(result.accepted) == 1


def test_a_team_cannot_play_itself():
    result = validate_events([event(away_team="Hull City")], now=NOW)
    assert result.issues[0].reason is Reason.STRUCTURAL_CHECK_FAILED


def test_year_old_fixture_arriving_as_new_looks_like_a_stale_cached_page():
    result = validate_events([event(commence_time=NOW - timedelta(days=400))], now=NOW)
    assert result.issues[0].reason is Reason.STALE


def test_normal_fixture_passes():
    assert len(validate_events([event()], now=NOW).accepted) == 1


@pytest.mark.parametrize("previous,current", [(2.0, 2.4), (2.0, 1.7), (3.0, 3.0)])
def test_ordinary_price_moves_are_not_flagged(previous, current):
    assert check_price_shift(previous, current) is None


@pytest.mark.parametrize("previous,current", [(2.0, 5.0), (4.0, 1.5)])
def test_large_price_moves_are_held_for_review(previous, current):
    issue = check_price_shift(previous, current)
    assert issue is not None and issue.reason is Reason.OUTLIER_SHIFT
    assert issue.observed["previous"] == previous


def test_outlier_gate_flags_rather_than_filters():
    # A genuine injury moves a market hard; this must be reviewable, not dropped.
    issue = check_price_shift(2.0, 6.0)
    assert "review" in issue.detail


def test_price_shift_rejects_a_nonpositive_baseline():
    with pytest.raises(ValueError):
        check_price_shift(0.0, 2.0)


def test_scrape_failure_must_be_constructed_deliberately():
    issue = scrape_failure("official_club_site", "captcha page returned")
    assert issue.reason is Reason.SCRAPE_FAILURE
    assert issue.provider == "official_club_site"


def test_a_huge_relative_move_at_long_odds_is_not_an_outlier():
    """A proportional bar alone is mis-scaled for the market it is applied to.

    40% of a 1.09 favourite is an enormous move; 40% of a 167.0 correct-score
    line is a Tuesday. Measured over the 102 genuine entries this gate has
    logged since its own `point` fix: every one of the 52 on h2h/h2h_lay is at
    least 8.43 probability points, while the 50 on micro-markets have a median
    of 2.90pp and a minimum of 0.47pp. So the log a human is meant to read was
    half filled with long-odds noise.
    """
    # cloudbet, correct score 3:4 - a 53% price move worth 0.67pp.
    assert check_price_shift(167.0, 79.0) is None

    # betfair, h2h Torino - a 70% price move worth 64.35pp.
    issue = check_price_shift(3.65, 1.09)
    assert issue is not None
    assert issue.reason is Reason.OUTLIER_SHIFT
    assert "+64.3pp of implied probability" in issue.detail


def test_a_small_relative_move_is_still_not_an_outlier_however_short_the_price():
    """Both bars, not either. A 2% move on a 1.02 shot is 1.9pp of probability
    and clears the new floor, but it is not the anomaly this gate looks for."""
    assert check_price_shift(1.02, 1.00001) is None
