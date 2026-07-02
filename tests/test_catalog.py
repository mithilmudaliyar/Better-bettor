"""What the market catalog can support, and what it only appears to.

Section 23's item 8 says to check that micro-markets scale before assuming they
do. The distinctions this module draws are the whole answer, so they are what is
tested: quoted is not modellable, untranslated is not history-less, and an empty
archive is not proof of anything at all.
"""

from better_bettor import catalog, service
from better_bettor.catalog import (
    MarketSupport,
    Support,
    archive_only,
    classify,
    render,
)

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


def test_a_modelled_market_too_few_books_price_is_not_reported_as_healthy():
    """The defect this state exists for, as it actually happened.

    `totals` was translated, modelled, backfilled and quoted on nine leagues -
    green on every axis this report used to check - and had never produced a
    single prediction, because the-odds-api was never asked for the market and
    cloudbet's lone quote is two short of a consensus. Quote VOLUME looked like
    health the whole time; there were thousands of them, all from one book.
    """
    supports = classify(
        {LIVE_TOTALS: 2086}, {"totals": 198_162}, {LIVE_TOTALS: 1}
    )
    market = support_for(supports, LIVE_TOTALS)

    assert market.support is Support.NO_CONSENSUS
    assert market.books == 1
    # The advice has to point at the fetcher. Every other layer was fine, and
    # a reader sent to the model or the archive finds nothing wrong there.
    assert "asked for this market" in market.blocker


def test_enough_books_is_modelled_again():
    supports = classify({LIVE_TOTALS: 2086}, {"totals": 198_162}, {LIVE_TOTALS: 6})

    assert support_for(supports, LIVE_TOTALS).support is Support.MODELLED


def test_books_counted_across_every_provider_key_for_one_market():
    """Two providers naming one market are two sources of consensus, not one each.

    `predict` de-vigs the canonical market, so the population that matters is
    every book pricing it under any provider's name. Counting per provider key
    would report two-books-plus-two-books as NO_CONSENSUS while `predict`
    happily sees four.
    """
    supports = classify(
        {LIVE_TOTALS: 100, "totals": 100},
        {"totals": 198_162},
        {LIVE_TOTALS: 1, "totals": 5},
    )

    assert support_for(supports, LIVE_TOTALS).support is Support.MODELLED
    assert support_for(supports, "totals").support is Support.MODELLED


def test_unmeasured_books_are_not_reported_as_zero_books():
    """Absent is not zero, which is the rule the first draft of this broke.

    A caller that did not count books has not discovered an unpriced market.
    Grading it as one turns a failure to observe into an observation of
    nothing, which is precisely what Section 4 exists to prevent - and it would
    have every caller that omits the argument reporting the whole board dead.
    """
    supports = classify({LIVE_H2H: 100}, {"h2h": 5000})
    market = support_for(supports, LIVE_H2H)

    assert market.books is None
    assert market.support is Support.MODELLED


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


def test_the_summary_counts_provider_keys_and_says_how_many_markets_they_reach():
    """Both providers ship what we model; only cloudbet ships the long tail.

    So counting provider keys doubles exactly the number a reader cares about
    and leaves the untranslated tail almost untouched, making the ratio look
    twice as good as it is. On the live board (2026-08-28) it read
    "4 modelled" for the 2 markets this system models, and disagreed with
    `service`'s coverage line for the same league ("epl 2/6 modelled") with no
    way for a reader to reconcile the two.
    """
    supports = classify(
        {LIVE_TOTALS: 100, "totals": 100, "soccer.correct_score/period=ft": 50},
        {"totals": 198_162},
        {LIVE_TOTALS: 3, "totals": 5, "soccer.correct_score/period=ft": 1},
    )

    out = render("epl", supports, [], hours=48, limit=50)

    assert "3 distinct provider market key(s) quoted" in out
    assert "2  modelled  (1 distinct market(s): totals)" in out


def test_a_state_whose_keys_are_already_one_per_market_gains_no_parenthesis():
    """Silent when the two numbers agree - the usual case, where it is noise.

    And never on untranslated keys: they have no canonical name by definition,
    so "0 distinct markets" would be true and would read as a fault.
    """
    supports = classify(
        {"totals": 100, "soccer.correct_score/period=ft": 50},
        {"totals": 198_162},
        {"totals": 5, "soccer.correct_score/period=ft": 1},
    )

    out = render("epl", supports, [], hours=48, limit=50)

    assert "1  modelled\n" in out
    assert "distinct market(s)" not in out


def test_the_window_covers_a_whole_cadence_rather_than_a_fixed_six_hours():
    """Otherwise the report is empty for most of every cycle.

    The loop ticks every 28 hours, so a 6-hour window found nothing 79% of the
    time and `catalog <league>` answered "No quote seen in the last 6h" to
    anyone who ran it between ticks. It says outright that it cannot tell a
    silent loop from an empty board, which is why that read as a limitation
    rather than as the same defect `predict`'s quote-age bound had - in the
    reader built to diagnose exactly that class of thing.

    Pinned against the cadence rather than restated, so raising the interval
    without raising this fails here instead of on a board a human is reading.
    """
    assert catalog.DEFAULT_WINDOW_HOURS == round(
        service.CONFIGURED_INTERVAL_SECONDS / 3600
    )


def test_the_books_column_says_which_population_it_counted():
    """Two numbers under one heading, which is the shape this project keeps
    finding.

    On a translated row the count is the CANONICAL market's books across every
    provider key mapping to it - so `soccer.total_goals/period=ft` renders 6
    where cloudbet alone quotes 1, the other 5 arriving under `totals` from
    the-odds-api. On an untranslated row it is that key's own count. Both are
    right for the question each answers, and a reader comparing two rows in
    one column is not told they are different questions.
    """
    text = render(
        "epl",
        [
            MarketSupport(
                "soccer.total_goals/period=ft", 720, 6, "totals", 23115, Support.MODELLED
            ),
            MarketSupport(
                "soccer.correct_score/period=ft", 1095, 1, None, 0, Support.UNTRANSLATED
            ),
        ],
        [],
        hours=24,
    )

    assert "CANONICAL market's books" in text


def test_a_table_of_only_untranslated_rows_does_not_explain_a_column_it_lacks():
    """The note is about translated rows. Printing it where none exist is one
    more line of unread text on a report whose whole problem is length."""
    text = render(
        "epl",
        [
            MarketSupport(
                "soccer.correct_score/period=ft", 1095, 1, None, 0, Support.UNTRANSLATED
            )
        ],
        [],
        hours=24,
    )

    assert "CANONICAL market's books" not in text


def test_a_filtered_deployment_does_not_claim_it_translates_everything(monkeypatch):
    """The inversion this note exists to prevent.

    With `BB_STORE_UNMODELLED=0` the store holds only h2h and totals, so the
    header would read "2 quoted, 0 untranslated" - which a reader takes as
    "we translate everything the provider ships". It is the exact opposite:
    the untranslated markets were never normalised. "Quoted" is a claim about
    the provider, and a filtered table cannot make it.
    """
    monkeypatch.setenv("BB_STORE_UNMODELLED", "0")

    text = render(
        "epl",
        [MarketSupport("h2h", 1077, 22, "h2h", 49108, Support.MODELLED)],
        [],
        hours=24,
    )

    assert "does not normalise markets nothing consumes" in text
    assert "raw_payloads" in text


def test_the_unfiltered_deployment_says_nothing_extra(monkeypatch):
    """The note is about a configuration, so it must not appear where that
    configuration is not set - one more unread line on a long report."""
    monkeypatch.delenv("BB_STORE_UNMODELLED", raising=False)

    text = render(
        "epl",
        [MarketSupport("h2h", 1077, 22, "h2h", 49108, Support.MODELLED)],
        [],
        hours=24,
    )

    assert "does not normalise" not in text
