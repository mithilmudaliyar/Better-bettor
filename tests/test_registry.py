"""Registry behaviour (Section 5) and its Section 19 CLV declaration rule."""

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
    # Deliberately a league that is plausible and genuinely unsupported. This
    # used to be "serie_a", which is now registered — a stand-in for "we do not
    # support this" has to be re-picked whenever support catches up with it.
    with pytest.raises(UnknownLeague, match="registered:"):
        load_registry().league("eredivisie")


def test_provider_without_a_key_for_a_league_raises_rather_than_defaulting():
    reg = load_registry()
    with pytest.raises(ProviderNotConfigured, match="rather than guessing"):
        reg.league("epl").provider_key("balldontlie")


def test_market_must_declare_clv_measurability(tmp_path):
    # Section 19: defaulting this would quietly decide how the gate treats the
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


def test_every_league_declares_a_key_for_every_provider_it_claims_to_support():
    """A missing provider key is not a small gap. `provider_key` raises rather
    than guessing, so the league simply disappears from that provider's runs —
    quietly, and only for that one league."""
    registry = load_registry()
    for league in registry.leagues_for_sport("soccer"):
        for provider in ("the_odds_api", "cloudbet", "football_data_couk"):
            assert league.provider_key(provider), f"{league.key} has no {provider} key"


def test_no_two_leagues_share_a_provider_key():
    """Two leagues pointing at one competition would merge two different
    populations into one model's training set without anything failing."""
    registry = load_registry()
    for provider in ("the_odds_api", "cloudbet", "football_data_couk", "api_football"):
        keys = [
            league.provider_keys[provider]
            for league in registry.leagues_for_sport("soccer")
            if provider in league.provider_keys
        ]
        assert len(keys) == len(set(keys)), f"duplicate {provider} key among leagues"


def test_the_backfillable_leagues_are_all_present():
    registry = load_registry()
    codes = {
        league.provider_key("football_data_couk")
        for league in registry.leagues_for_sport("soccer")
    }
    # SC0 (scottish_prem) parked 2026-12-02 to fund NBA from its quota;
    # it lives under `parked_leagues` in the registry, unread by the loader.
    assert codes == {"E0", "E1", "E2", "E3", "SP1", "D1", "I1", "F1"}


@pytest.mark.parametrize(
    ("provider_spelling", "canonical"),
    [
        ("Liverpool FC", "Liverpool"),
        ("Arsenal FC", "Arsenal"),
        ("Everton FC", "Everton"),
        ("Sunderland AFC", "Sunderland"),
        ("Brighton & Hove Albion", "Brighton and Hove Albion"),
        # A prefixed AFC is part of the club's canonical name, not a suffix to
        # strip — the distinction a blanket "drop FC" rule would get wrong.
        ("AFC Bournemouth", "AFC Bournemouth"),
    ],
)
def test_provider_spellings_resolve_to_one_canonical_club(provider_spelling, canonical):
    assert load_registry().league("epl").canonical_team(provider_spelling) == canonical


def test_event_identity_is_normalized_in_exactly_one_place():
    """Three byte-identical copies of the slug existed, in three modules.

    `registry._slug` carried a docstring asserting it was "the same
    normalization build_event_key uses" - which was true and enforced by
    nothing. Had either drifted, every alias would have kept matching the
    registry's spelling and none would have matched the event key it was
    meant to merge, silently, on the one quantity this system keys everything
    on.
    """
    import pathlib

    package = pathlib.Path(__file__).resolve().parents[1] / "src" / "better_bettor"
    definitions = [
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if "ch.isalnum()" in path.read_text(encoding="utf-8")
    ]

    assert definitions == ["models.py"], (
        "team_slug decides event identity; a second copy is a second identity"
    )
