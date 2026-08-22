"""Registry behaviour (Section 5) and its Section 18 CLV declaration rule."""

import pytest

from better_bettor.registry import (
    ProviderNotConfigured,
    UnknownLeague,
    load_registry,
)

MINIMAL = """
sports:
  soccer:
    display_name: Soccer
    leagues:
      epl:
        display_name: English Premier League
        provider_keys:
          the_odds_api: soccer_epl
          cloudbet: soccer-england-premier-league
        markets:
          - key: h2h
            clv_measurable: true
odds_providers: [cloudbet, the_odds_api]
"""


def write(tmp_path, text):
    path = tmp_path / "registry.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_the_real_shipped_registry():
    reg = load_registry()
    epl = reg.league("epl")
    assert epl.sport == "soccer"
    assert epl.markets


def test_resolves_the_same_league_to_each_providers_own_key():
    # The whole point: providers name one league four different ways, and
    # getting it wrong silently ingests a different competition.
    epl = load_registry().league("epl")
    assert epl.provider_key("the_odds_api") == "soccer_epl"
    assert epl.provider_key("cloudbet") == "soccer-england-premier-league"
    assert epl.provider_key("football_data_couk") == "E0"


def test_unknown_league_raises_and_lists_what_is_registered():
    with pytest.raises(UnknownLeague, match="registered:"):
        load_registry().league("serie_a")


def test_provider_without_a_key_for_a_league_raises_rather_than_defaulting():
    reg = load_registry()
    with pytest.raises(ProviderNotConfigured, match="rather than guessing"):
        reg.league("epl").provider_key("balldontlie")


def test_market_must_declare_clv_measurability(tmp_path):
    # Section 18: defaulting this would quietly decide how the gate treats the
    # market. An omission is an error, not an assumption.
    bad = MINIMAL.replace("            clv_measurable: true\n", "")
    with pytest.raises(ValueError, match="clv_measurable"):
        load_registry(write(tmp_path, bad))


def test_market_missing_a_key_is_rejected(tmp_path):
    bad = MINIMAL.replace("          - key: h2h", "          - display_name: nameless")
    with pytest.raises(ValueError, match="missing its key"):
        load_registry(write(tmp_path, bad))


def test_provider_priority_order_is_preserved(tmp_path):
    # Order is the pool's failover priority, so it must survive loading.
    reg = load_registry(write(tmp_path, MINIMAL))
    assert reg.odds_providers == ("cloudbet", "the_odds_api")


def test_lookup_by_sport_and_by_provider():
    reg = load_registry()
    assert {lg.key for lg in reg.leagues_for_sport("soccer")} >= {"epl", "efl_champ"}
    assert reg.leagues_for_sport("cricket") == ()  # unsupported -> no phantom picks
    assert all("cloudbet" in lg.provider_keys for lg in reg.leagues_for_provider("cloudbet"))


def test_unregistered_market_lookup_raises():
    with pytest.raises(KeyError, match="not registered"):
        load_registry().league("epl").market("soccer.corner_handicap")
