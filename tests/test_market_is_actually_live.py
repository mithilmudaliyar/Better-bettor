"""The three-way check the `totals` defect was written up as a rule, not a test.

CLAUDE.md states it outright, after `totals` was registered on nine leagues,
modelled, backtested on all of them, and never once predicted:

    a market is live only when the registry, the translator, AND the fetcher
    all name it, and each of those is a different file. Two out of three fails
    as silence, and silence is the state this system is best at producing
    convincingly.

Phase 6 supplied the registry entry and the Cloudbet alias and verified them
live on one fixture. The third requirement - that a provider be *asked* for the
market - lives in a connector, and `DEFAULT_MARKETS = "h2h"` meant the-odds-api
was never asked. Its twenty books contributed nothing, Cloudbet's single price
sat two short of the consensus minimum, and every totals fixture on every league
was declined correctly and silently on every tick for weeks.

Nothing failed. Nothing was red. The rule was then written down - which is what
this codebase does instead of writing a test, and which its own later entries
name as the recurring cause: a comment is not a guard.
"""

from __future__ import annotations

import pytest

from better_bettor.canonical import MARKET_ALIASES
from better_bettor.features import MARKETS
from better_bettor.predict import MIN_BOOKS_FOR_CONSENSUS
from better_bettor.registry import load_registry
from better_bettor.sources import the_odds_api

REGISTRY = load_registry()

# Every market the live loop will actually try to predict: registered AND
# modelled. The registry catalog is deliberately broader than the model factory
# (Section 6), so a registered market with no MarketDefinition is a catalog
# entry rather than a defect, and `service` reports those as coverage.
LIVE = sorted(
    {
        spec.key
        for league in REGISTRY.leagues.values()
        for spec in league.markets
        if spec.key in MARKETS
    }
)


def test_there_is_something_to_check():
    """A comprehension that matches nothing passes every test below it.

    The same failure mode as the `[settled(...)] * 100` fixtures, which were
    one object referenced a hundred times and went green throughout.
    """
    assert set(LIVE) >= {"h2h", "totals"}


@pytest.mark.parametrize("market", LIVE)
def test_a_modelled_market_can_be_translated_off_a_live_board(market):
    """The translator half.

    An untranslated market reads as a market with no liquidity, which is a
    legitimate state the loop is supposed to reach quietly - so nothing reports
    it.
    """
    assert market in set(MARKET_ALIASES.values()), (
        f"{market} is registered and modelled, and no provider market key in "
        "canonical.MARKET_ALIASES maps to it, so every quote for it would be "
        "counted as a translation failure"
    )


@pytest.mark.parametrize("market", LIVE)
def test_a_modelled_market_is_actually_requested_from_the_wide_provider(market):
    """The fetcher half, and the one that was missing.

    Asked of the-odds-api specifically rather than of any provider, because
    `predict` needs three books before it will price a fixture and Cloudbet is
    one book. A market only Cloudbet is asked for can never clear the consensus
    minimum - which is exactly how this failed the first time, and it failed as
    a correct, silent decline rather than as an error.
    """
    requested = {part.strip() for part in the_odds_api.DEFAULT_MARKETS.split(",")}
    reaching = {
        provider_key
        for provider_key, canonical in MARKET_ALIASES.items()
        if canonical == market
    }
    assert requested & reaching, (
        f"{market} is registered and modelled, but the-odds-api is asked only "
        f"for {sorted(requested)}. Cloudbet alone is one book against the "
        f"{MIN_BOOKS_FOR_CONSENSUS}-book minimum, so every fixture would be "
        "declined - correctly, silently, and for as long as nobody looked."
    )


def test_one_spelling_of_each_market_key_across_the_whole_pipeline():
    """It was three, agreeing by coincidence.

    `features` defines the model factory's key, the football-data connector
    wrote `historical_odds.market_key` from its own constant, and
    `db.load_training_matches` defaulted to a bare "h2h" literal. Rename the
    market in one and the archive still holds the old string, so a backtest
    looks up a key no row carries, finds nothing priced, and reports "market
    not measurable - no priced rows in any fold".

    That reads as a data problem, not as a rename, which is the whole reason
    this is worth a test rather than a comment.
    """
    import inspect

    from better_bettor.features import ASIAN_HANDICAP, MATCH_ODDS, TOTALS
    from better_bettor.sources import football_data
    from better_bettor.storage import db

    assert football_data.MARKET_1X2 is MATCH_ODDS
    assert football_data.MARKET_TOTALS is TOTALS
    assert football_data.MARKET_AH is ASIAN_HANDICAP

    default = inspect.signature(db.load_training_matches).parameters["market_key"]
    assert default.default is MATCH_ODDS, (
        "a literal default agrees with the archive only until someone renames"
    )


def test_a_modelled_market_promised_clv_has_an_archive_that_carries_it():
    """`clv_measurable` decides WHICH Section 19 bar a market has to clear.

    True routes it to the CLV criterion; false routes it to the substitute bar,
    which is stricter on every axis and exists "because Section 6's
    micro-markets must not be stuck in Phase B forever". So a market that
    promises CLV and has no archive to measure it from gets the CLV bar,
    returns None from it, and is blocked permanently - by the criterion whose
    whole design is that None is not False.

    Measured against the working archive 2026-08-28: it carries exactly three
    market keys - h2h (1,389,972 rows), asian_handicap (268,360) and totals
    (199,140) - and nothing else. The registry declares `clv_measurable: true`
    on six markets per league, four of which the archive has never held a row
    for.

    Only MODELLED markets are checked. An unmodelled catalogue entry never
    reaches Phase B at all, and Section 6 wants the catalogue broader than the
    factory on purpose - the check is that we do not PROMISE a measurement for
    a market we both model and cannot measure.

    Static, against the archive connector's own market constants rather than
    against a database: the connector is what fills the archive, so a market it
    never writes is one no amount of backfilling produces.
    """
    from better_bettor.sources.football_data import (
        MARKET_1X2,
        MARKET_AH,
        MARKET_TOTALS,
    )

    archived = {MARKET_1X2, MARKET_TOTALS, MARKET_AH}
    registry = load_registry()

    promised = {
        (league_key, market.key)
        for league_key, league in registry.leagues.items()
        for market in league.markets
        if market.clv_measurable and market.key in MARKETS
    }

    assert promised, "the sweep must have found the registered markets at all"
    unmeasurable = {pair for pair in promised if pair[1] not in archived}
    assert not unmeasurable, (
        "modelled, promised CLV, and the archive connector never writes it - "
        f"Section 19 would block these forever rather than apply its substitute "
        f"bar: {sorted(unmeasurable)}"
    )
