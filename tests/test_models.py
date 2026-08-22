"""Section 21 hardening enforced at the type boundary.

These are the guards that stop a malformed API response from silently
corrupting a feature or settling a bet incorrectly.
"""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from better_bettor.models import (
    Confirmation,
    Event,
    OddsQuote,
    Provenance,
    SourceKind,
    build_event_key,
)

UTC_NOW = datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc)
PROV = Provenance(provider="the_odds_api", kind=SourceKind.ODDS, ingested_at=UTC_NOW)


def quote(**overrides):
    defaults = dict(
        event_key="soccer_epl:2026-08-22:hullcity:manchesterunited",
        market_key="h2h",
        outcome_name="Hull City",
        decimal_odds=3.5,
        bookmaker_key="betfair_ex_uk",
        observed_at=UTC_NOW,
        provenance=PROV,
    )
    return OddsQuote(**{**defaults, **overrides})


@pytest.mark.parametrize("bad_price", [1.0, 0.5, 0.0, -2.0])
def test_rejects_impossible_decimal_odds(bad_price):
    # Section 21: "reject and flag decimal odds <= 1.0".
    with pytest.raises(ValidationError, match="decimal odds must be"):
        quote(decimal_odds=bad_price)


def test_accepts_a_price_just_above_evens():
    assert quote(decimal_odds=1.01).decimal_odds == 1.01


def test_rejects_naive_timestamps_rather_than_assuming_utc():
    # Guessing a timezone is how "is this match already live?" goes quietly wrong.
    with pytest.raises(ValidationError, match="timezone-aware"):
        quote(observed_at=datetime(2026, 8, 22, 12, 0))


def test_normalizes_non_utc_timestamps_to_utc():
    ist = timezone(timedelta(hours=5, minutes=30))
    q = quote(observed_at=datetime(2026, 8, 22, 17, 30, tzinfo=ist))
    assert q.observed_at == UTC_NOW
    assert q.observed_at.tzinfo == timezone.utc


def test_quotes_are_immutable():
    # Coding standard: never mutate in place; an ingested tick is a fact.
    with pytest.raises(ValidationError):
        quote().decimal_odds = 2.0


def test_implied_probability_is_the_reciprocal_with_vig_intact():
    assert quote(decimal_odds=4.0).implied_probability == 0.25


def test_idempotency_key_is_stable_for_the_same_observation():
    # Section 21: a retried request must not double-write.
    assert quote().idempotency_key == quote().idempotency_key


@pytest.mark.parametrize(
    "field,value",
    [
        ("bookmaker_key", "coral"),
        ("outcome_name", "Draw"),
        ("market_key", "h2h_lay"),
        ("observed_at", UTC_NOW + timedelta(seconds=1)),
        ("point", 2.5),
    ],
)
def test_idempotency_key_distinguishes_genuinely_different_observations(field, value):
    assert quote().idempotency_key != quote(**{field: value}).idempotency_key


def test_event_key_reconciles_the_same_match_across_providers():
    # Providers disagree on kickoff by minutes and on their own event ids, but
    # not on the day or the teams — so the canonical key uses those.
    a = build_event_key("soccer_epl", "Hull City", "Manchester United", UTC_NOW)
    b = build_event_key(
        "soccer_epl", "hull city", "manchester united", UTC_NOW + timedelta(minutes=5)
    )
    assert a == b


def test_event_key_separates_the_reverse_fixture():
    home = build_event_key("soccer_epl", "Hull City", "Manchester United", UTC_NOW)
    away = build_event_key("soccer_epl", "Manchester United", "Hull City", UTC_NOW)
    assert home != away


def test_scraped_provenance_stays_distinguishable_from_clean_api_data():
    # Section 3/4: scraped data must not be flattened to the same trust level.
    scraped = Provenance(
        provider="official_club_site",
        kind=SourceKind.NEWS,
        ingested_at=UTC_NOW,
        is_scraped=True,
        confirmation=Confirmation.UNCONFIRMED,
    )
    assert scraped.is_scraped
    assert scraped.confirmation is Confirmation.UNCONFIRMED
    assert PROV.confirmation is Confirmation.OFFICIAL


def test_event_requires_utc_commence_time():
    with pytest.raises(ValidationError, match="timezone-aware"):
        Event(
            event_key="k",
            sport_key="soccer_epl",
            league_key="epl",
            home_team="A",
            away_team="B",
            commence_time=datetime(2026, 8, 22, 12, 0),
            provenance=PROV,
        )
