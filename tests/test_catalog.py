"""What the market catalog can support, and what it only appears to.

Section 23's item 8 says to check that micro-markets scale before assuming they
do. The distinctions this module draws are the whole answer, so they are what is
tested: quoted is not modellable, untranslated is not history-less, and an empty
archive is not proof of anything at all.
"""

from better_bettor import catalog
from better_bettor.catalog import Support, archive_only, classify, render

# Real keys, so a rename in canonical.py or features.py surfaces here as a
# failure rather than as a test that keeps passing about nothing.
LIVE_H2H = "h2h"
LIVE_TOTALS = "soccer.total_goals/period=ft"
LIVE_AH = "soccer.asian_handicap/period=ft"
LIVE_CORRECT_SCORE = "soccer.correct_score/period=ft"


def support_for(supports, provider_key):
    return next(s for s in supports if s.provider_key == provider_key)


def test_a_modelled_market_is_reported_as_modelled():
    supports = classify({LIVE_H2H: 100}, {"h2h": 5000})

    assert support_for(supports, LIVE_H2H).support is Support.MODELLED


def test_a_market_the_provider_names_and_we_do_not_know_is_untranslated():
    """Not "no history" - we have not read the present, which is a different
    problem with a different fix (one line in canonical.MARKET_ALIASES)."""
    supports = classify({LIVE_CORRECT_SCORE: 4687}, {"h2h": 5000})

    market = support_for(supports, LIVE_CORRECT_SCORE)
    assert market.support is Support.UNTRANSLATED
    assert market.canonical_key is None
    assert "canonical.MARKET_ALIASES" in market.blocker


def test_cloudbets_asian_handicap_is_currently_untranslated():
    """The live board's state as of 2026-08-24, pinned so a change is visible.

    Cloudbet quotes it and `canonical` has no alias for it, so the pipeline
    cannot reach it - even though the archive holds 28,944 EPL rows of it. That
    combination is the whole finding of the item-8 audit: the blocker is a
    missing alias, not missing history. When the alias is added this becomes
    TRANSLATED, and this test should be updated to say so.
    """
    supports = classify({LIVE_AH: 2384}, {"asian_handicap": 28944, "h2h": 5000})

    assert support_for(supports, LIVE_AH).support is Support.UNTRANSLATED


# A market that is translated but not modelled. No real key is in that state
# today - every alias points at h2h or totals, and both have definitions - so
# the two branches below would otherwise be untestable until a third market is
# added, which is exactly when a mistake in them would go live.
FAKE_LIVE = "provider.btts/period=ft"
FAKE_CANONICAL = "btts"


def with_alias(monkeypatch):
    monkeypatch.setitem(catalog.MARKET_ALIASES, FAKE_LIVE, FAKE_CANONICAL)


def test_an_empty_archive_is_not_reported_as_no_history(monkeypatch):
    """The load-bearing one, and the bug this module actually shipped with for
    one run.

    The first version joined `historical_odds` to `events` to filter by league.
    No archive row has an `events` row - the backfill writes straight to
    `historical_odds` - so the join returned nothing and the report announced
    that no market had any history. A wrong query and a real finding are
    indistinguishable when both produce an empty set, so an empty archive map
    must say "unknown" rather than "none".
    """
    with_alias(monkeypatch)

    market = support_for(classify({FAKE_LIVE: 50}, {}), FAKE_LIVE)

    assert market.support is not Support.NO_HISTORY
    assert market.support is Support.ARCHIVE_UNKNOWN
    assert "unknown" in market.blocker


def test_a_translated_market_with_history_and_no_definition_is_work_not_a_blocker(
    monkeypatch,
):
    with_alias(monkeypatch)

    market = support_for(
        classify({FAKE_LIVE: 2384}, {FAKE_CANONICAL: 28944}), FAKE_LIVE
    )

    assert market.support is Support.TRANSLATED
    assert market.archive_rows == 28944
    assert "MarketDefinition" in market.blocker


def test_a_translated_market_the_archive_never_carried_is_no_history(monkeypatch):
    """Distinct from ARCHIVE_UNKNOWN: here the archive WAS read successfully and
    genuinely does not hold this market. Not fixable in code."""
    with_alias(monkeypatch)

    market = support_for(classify({FAKE_LIVE: 50}, {"h2h": 5000}), FAKE_LIVE)

    assert market.support is Support.NO_HISTORY
    assert "Not fixable in code" in market.blocker


def test_markets_are_listed_busiest_first():
    supports = classify({LIVE_H2H: 10, LIVE_CORRECT_SCORE: 500}, {"h2h": 1})

    assert [s.provider_key for s in supports] == [LIVE_CORRECT_SCORE, LIVE_H2H]


# --------------------------------------------------------------------------
# The other direction: history nothing live reaches
# --------------------------------------------------------------------------


def test_archive_markets_no_live_key_reaches_are_surfaced():
    """The actionable half. A market with history and no alias never appears in
    the live listing to announce itself - that listing is keyed on what the
    board quotes, and this one is not being translated off the board."""
    unreachable = archive_only({"asian_handicap": 28944, "h2h": 193692}, {LIVE_H2H: 1})

    assert unreachable == [("asian_handicap", 28944)]


def test_a_reachable_archive_market_is_not_listed_as_unreachable():
    assert archive_only({"h2h": 100}, {LIVE_H2H: 1}) == []


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def test_an_empty_board_says_it_cannot_tell_which_kind_of_empty():
    """No quotes is either a stopped loop or a board with nothing on it, and
    this report cannot distinguish them - so it names both rather than picking
    one."""
    report = render("epl", [], [], hours=6)

    assert "service status" in report
    assert "ingest" in report


def test_the_listing_says_how_many_it_did_not_list():
    """A truncated list of 15 that does not say so reads as complete."""
    live = {f"soccer.market_{i}/period=ft": 100 - i for i in range(20)}
    report = render("epl", classify(live, {"h2h": 1}), [], hours=6, limit=5)

    assert "and 15 more" in report


def test_the_report_states_that_quoted_is_not_modellable():
    report = render("epl", classify({LIVE_H2H: 5}, {"h2h": 1}), [], hours=6)

    assert "walk-forward" in report
