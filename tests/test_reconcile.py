"""Reconciling stored events against the current registry (Sections 4, 5, 22).

The distinction these tests exist to protect is between a split that is
happening NOW (a code bug — deleting it removes the evidence and it comes
straight back) and residue from before the registry was corrected (safe to
quarantine). Getting that backwards is how a cleanup hides a live defect.
"""

from datetime import UTC, datetime, timedelta

import pytest

from better_bettor import reconcile
from better_bettor.reconcile import Superseded, _in_latest_tick, rebuild_key, render
from better_bettor.registry import load_registry

NOW = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
REGISTRY = load_registry()


def superseded(
    key, rebuilt="epl:2026-08-23:a:b", *, quotes=10, live=False, last=NOW, predictions=0
):
    return Superseded(
        event_key=key, rebuilt_key=rebuilt, home_team="A", away_team="B",
        commence_time=NOW, quotes=quotes, last_quote=last,
        reason="team alias resolves to a different canonical name", is_live=live,
        predictions=predictions,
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


# --------------------------------------------------------------------------
# One fixture under two keys — the half `find_superseded` cannot see
# --------------------------------------------------------------------------


def test_two_spellings_of_one_club_are_recognised():
    """Every observed split is one provider's long name against another's short.

    `vfbstuttgart`/`stuttgart`, `celticglasgow`/`celtic`, `estactroyes`/`troyes`.
    """
    assert reconcile._same_club("vfbstuttgart", "stuttgart")
    assert reconcile._same_club("celticglasgow", "celtic")
    assert reconcile._same_club("estactroyes", "troyes")
    assert reconcile._same_club("sv07elversberg", "elversberg")


def test_accents_do_not_hide_a_split():
    """`1fckoln` and `1fckoln` with an umlaut are one club to a reader and two
    strings to a database. Folded for comparison only - event identity keeps
    whatever the canonical name gives it."""
    assert reconcile._same_club("1fck\u00f6ln", "fckoln")
    assert reconcile._same_club("atl\u00e9ticomadrid", "atleticomadrid")


def test_two_different_clubs_are_not_merged():
    """The check must not collapse a real fixture into another one."""
    assert not reconcile._same_club("arsenal", "chelsea")
    assert not reconcile._same_club("manchestercity", "manchesterunited")
    assert not reconcile._same_club("realmadrid", "realsociedad")


def test_the_smaller_half_is_what_a_split_costs():
    """A split does not merely duplicate a row - it takes a price out of the
    market, because `predict` de-vigs whichever half it reads."""
    split = reconcile.SplitFixture(
        league_key="bundesliga",
        commence_time=datetime(2026, 8, 29, 13, 30, tzinfo=UTC),
        keys=("a", "b"),
        books=(20, 1),
        clubs=(("FSV Mainz 05", "FSV Mainz"),),
    )

    assert split.lost_books == 1


def split(*, keys, books, fresh=(), clubs=(("A", "B"),)):
    return reconcile.SplitFixture(
        league_key="bundesliga",
        commence_time=datetime(2026, 8, 29, 13, 30, tzinfo=UTC),
        keys=keys, books=books, fresh=fresh, clubs=clubs,
    )


def test_a_fixture_under_five_keys_is_one_split_and_not_ten():
    """Pairs are how a split is DETECTED, never how it is counted.

    A component of five keys yields C(5,2)=10 pairs, and one entry per pair
    reported ten split fixtures and subtracted the same books ten times. On
    2026-08-27: 209 reported across nine leagues against 103 real ones.
    """
    merged = []
    reconcile._absorb(merged, {"a", "b"}, {("A", "B")})
    reconcile._absorb(merged, {"b", "c"}, {("B", "C")})
    reconcile._absorb(merged, {"a", "c"}, set())

    assert len(merged) == 1
    assert merged[0]["keys"] == {"a", "b", "c"}


def test_the_cost_is_every_key_except_the_best_served_one():
    """`predict` reads one key and de-vigs what it finds there. With 15/14/1
    the fifteen it sees are not the cost; the other fifteen are. `min` was
    right for a pair and wrong the moment a fixture had three keys."""
    assert split(keys=("a", "b", "c"), books=(15, 14, 1)).lost_books == 15


def test_a_split_costs_nothing_further_once_only_one_key_is_still_quoted():
    """`lost_books` is the right number for the total and the wrong one for
    the rate. Two Elversberg fixtures losing 2 book prices a tick reported 23,
    because their components still hold the keys an alias merged away."""
    merged = split(keys=("a", "b", "c"), books=(20, 20, 1), fresh=(True, False, False))

    assert not merged.is_live
    assert merged.lost_books == 21, "the total is unchanged"
    assert merged.lost_books_now == 0, "and nothing is being lost now"


def test_a_split_is_live_only_when_two_of_its_keys_were_quoted_this_pass():
    live = split(keys=("a", "b", "c"), books=(20, 1, 20), fresh=(True, True, False))

    assert live.is_live
    assert live.lost_books_now == 1, "over the current keys only"


def test_the_report_leads_with_the_splits_that_are_still_happening():
    """101 of 103 real splits were residue on 2026-08-27 and 2 were live. A
    panel that pools them buries the only two anybody can act on."""
    out = render(
        league_key="bundesliga",
        superseded=[], synthetic=[], suggestions=[], unresolved=[],
        splits=[
            split(keys=("dead1", "dead2"), books=(9, 3), fresh=(True, False)),
            split(keys=("live1", "live2"), books=(20, 1), fresh=(True, True)),
        ],
    )

    assert "1 are STILL SPLITTING on the most recent tick" in out
    assert "1 book price(s) every tick" in out
    assert "1 are no longer splitting" in out
    assert out.index("STILL SPLITTING") < out.index("no longer splitting")


def test_an_alias_suggestion_is_a_paste_ready_registry_line():
    suggestion = reconcile.AliasSuggestion("Celtic", "Celtic Glasgow", fixtures=2)

    assert suggestion.line.strip() == "Celtic: [Celtic Glasgow]"


def test_a_long_form_that_is_not_a_superset_is_still_caught():
    """`hearts` and `heartofmidlothianfc` share `heart` and neither contains
    the other, so containment missed that split entirely - it was not merely
    unsuggested, it was invisible."""
    assert reconcile._same_club("hearts", "heartofmidlothianfc")


def test_clubs_that_share_a_city_are_not_merged():
    """The prefix fallback's whole risk, pinned.

    These pairs share long prefixes and are different clubs. Merging any of
    them would put two teams under one event identity permanently, and nothing
    downstream could tell.
    """
    for left, right in (
        ("manchestercity", "manchesterunited"),
        ("sheffieldunited", "sheffieldwednesday"),
        ("bristolcity", "bristolrovers"),
        ("realmadrid", "realsociedad"),
        ("borussiadortmund", "borussiamonchengladbach"),
    ):
        assert not reconcile._same_club(left, right), f"{left} / {right}"


def test_the_report_says_what_leaving_the_residue_costs():
    """A superseded key is not only noise. `settle` joins `match_results` on
    `event_key` and the archive publishes under the CANONICAL key, so every
    prediction logged against a superseded one waits forever for a result that
    arrives under a different name. 284 of 735 prediction rows on 2026-08-27,
    and nothing reported it - the quarantine decision was being made without
    the number that makes it a decision."""
    out = render(
        league_key="la_liga",
        superseded=[
            superseded("la_liga:2026-08-29:realsociedad:espanyol", predictions=5),
            superseded("la_liga:2026-08-30:celta:athleticbilbao", predictions=0),
        ],
        splits=[],
        suggestions=[],
        unresolved=[],
        synthetic=[],
    )
    assert "5 prediction(s) are logged against these keys and can never settle" in out
    assert "5 stranded prediction(s)" in out
    # A key with no predictions says nothing rather than "0 stranded", which
    # would read as a measured absence on a line that is already long.
    assert "0 stranded" not in out


def test_the_report_separates_a_lost_observation_from_a_duplicate_one():
    """The raw stranded count is alarming and almost entirely redundant.

    `predict` re-logs every still-live fixture on every tick, so once an alias
    lands the loop writes the same outcomes under the canonical key and the old
    rows become duplicates. On 2026-08-27: 284 stranded rows, 229 distinct
    outcomes, 223 with a twin and 6 without. Printing only the 284 makes a
    six-observation loss read as a catastrophe, and printing only the 6 hides
    what is being deleted.
    """
    stale = [superseded("la_liga:2026-08-29:realsociedad:espanyol", predictions=57)]

    out = render(
        league_key="la_liga", superseded=stale, splits=[], suggestions=[],
        unresolved=[], synthetic=[], unrecoverable=6,
    )
    assert "57 prediction(s)" in out
    assert "6 of them name an outcome the ledger holds NOWHERE else" in out

    # Not measured is not zero. A report that silently prints "0 unique" when
    # nobody counted would authorise a deletion on evidence that was never
    # gathered - the same tri-state rule as Criterion.met and Breaker.tripped.
    unmeasured = render(
        league_key="la_liga", superseded=stale, splits=[], suggestions=[],
        unresolved=[], synthetic=[],
    )
    assert "was not measured, which is not the same as none being unique" in unmeasured


def test_a_canonical_name_the_archive_does_not_use_hides_that_club_s_history():
    """Event keys are built from slugs, so this passes every key-level check.

    2026-08-26's alias generation wrote the archive SLUG as the canonical name -
    `Qpr`, `Westbrom`, `Athmadrid`, `Parissg` - instead of the archive's own
    spelling. `event_key` slugs both sides, so nothing about identity broke and
    `reconcile` reported nothing. The feature store keys team state on the RAW
    archive name, so every one of those clubs predicted with zero matches
    played, default Elo and imputed form: 13 clubs, five leagues, 6,731
    team-matches invisible.
    """
    counts = {"West Brom": 460, "Westbrom": 2, "Blackburn": 300}

    found = reconcile.forked_names(
        "efl_champ", counts, {"westbrom": "Westbrom", "blackburn": "Blackburn"}
    )

    assert [f.canonical for f in found] == ["Westbrom"]
    assert found[0].archive_name == "West Brom"
    assert found[0].archive_matches == 460
    assert found[0].canonical_matches == 2


def test_the_registry_pointing_at_the_archive_s_own_spelling_is_not_a_finding():
    """The fork can persist in the data - the current-season backfill has
    already written rows under the old name - and it stops mattering the moment
    the registry names the side the history is on."""
    counts = {"West Brom": 460, "Westbrom": 2}
    assert reconcile.forked_names("efl_champ", counts, {"westbrom": "West Brom"}) == []
    # And a club spelled one way is never a fork, however it is aliased.
    assert reconcile.forked_names("efl_champ", {"Blackburn": 9}, {"blackburn": "Blackburn"}) == []


def _split(clubs, keys=("a", "b")):
    return reconcile.SplitFixture(
        league_key="la_liga",
        commence_time=datetime(2026, 8, 29, 13, 30, tzinfo=UTC),
        keys=keys,
        books=(20, 1),
        clubs=clubs,
    )


def test_a_split_both_of_whose_spellings_the_registry_already_maps_is_not_a_decision():
    """The panel that says a human must choose must only hold real choices.

    `alias_suggestions` needs exactly one side to be the archive's own spelling
    in order to know which is canonical, so a pair where NEITHER is produces no
    suggestion - and the split then fell into "NEITHER spelling in the
    archive", the panel that asks a person to adjudicate a merge.

    That is right for Elversberg, which the archive does not carry. It was
    wrong for `Atletico Madrid` against its accented twin, where the registry
    already maps both onto `Ath Madrid` and the archive has that name: two
    of la_liga's twelve splits were being presented as outstanding decisions
    that had been settled days earlier. Inflating the count of decisions is
    how the one real decision gets lost.
    """
    league = load_registry().leagues["la_liga"]

    settled = _split((("Atletico Madrid", "Atlético Madrid"),))
    assert reconcile.split_already_merged(league, settled)

    genuine = _split((("Elversberg", "SV 07 Elversberg"),))
    assert not reconcile.split_already_merged(league, genuine)

    # No clubs recorded is not evidence of a merge - it is no evidence at all.
    assert not reconcile.split_already_merged(league, _split(()))
    assert not reconcile.split_already_merged(None, settled)


def test_an_alias_already_in_the_registry_is_marked_applied_by_slug_not_by_name():
    """Two questions of one list, and a comparison at the level identity uses.

    Stored events keep the spelling they were written with, so a split an alias
    has since merged is still two rows and still produces a pair. All 128 pairs
    across the nine leagues were of that kind and the report told a human to
    add every one - and `unresolved_team_names`, three hundred lines down, had
    already written the reason down and acted on it.

    The comparison has to be on SLUGS, because that is what event identity is:
    the registry's canonical `La Coruna` and the stored `Lacoruna` are one key
    and two strings, and comparing names reported 8 of the 128 as outstanding
    when none were.
    """
    league = load_registry().leagues["la_liga"]
    assert league.canonical_team("RC Deportivo La Coruna") == "La Coruna"

    applied = reconcile.AliasSuggestion(
        canonical="Lacoruna", alias="RC Deportivo La Coruna", fixtures=1, applied=True
    )
    # The names differ; the slugs do not, which is the level that decides keys.
    assert applied.canonical != league.canonical_team(applied.alias)
    assert reconcile._slug_of(applied.canonical) == reconcile._slug_of(
        league.canonical_team(applied.alias)
    )

    # An unapplied pair is what the "Add these" block is for, and only that.
    text = render(
        "la_liga",
        [],
        [],
        splits=[_split((("Lacoruna", "RC Deportivo La Coruna"),))],
        suggestions=[applied],
    )
    assert "Add these under" not in text
    assert "1 further pair(s) are ALREADY in config/registry.yaml" in text


def _fixture(event_key, home, away="Valencia"):
    return {
        "event_key": event_key,
        "league_key": "la_liga",
        "home_team": home,
        "away_team": away,
        "commence_time": datetime(2026, 8, 30, 19, 0, tzinfo=UTC),
    }


def test_a_dead_key_is_dropped_only_when_its_replacement_is_also_there():
    """Deduplication, never a filter - the distinction is the whole guard.

    `load_upcoming_fixtures` returns every stored event, and 102 of the 179 in
    the 72h window (56%) are keys no provider has written to since the aliases
    landed. They can never be predicted on and are indistinguishable there from
    a fixture that failed to convert, which has now cost three separate
    readers - the conversion rate divided by them, the recommendation panel
    ranked them, and `predict` emitted one skipped-for-no-live-price note per
    dead key on every tick.

    But a superseded key whose canonical twin is NOT in the list is the only
    copy of that fixture there is. Dropping it would lose a fixture rather
    than a duplicate, so the replacement has to be present for the drop.
    """
    registry = load_registry()
    stale = _fixture("la_liga:2026-08-30:celtavigo:valencia", "Celta Vigo")
    current = _fixture("la_liga:2026-08-30:celta:valencia", "Celta")

    both = reconcile.drop_superseded_duplicates([stale, current], "la_liga", registry)
    assert both == [current], "the key the loop actually writes to is the survivor"

    # The load-bearing half: alone, the stale row is the fixture.
    alone = reconcile.drop_superseded_duplicates([stale], "la_liga", registry)
    assert alone == [stale]

    # A key that rebuilds to itself is never touched.
    assert reconcile.drop_superseded_duplicates([current], "la_liga", registry) == [
        current
    ]


def test_a_fixture_whose_league_cannot_be_rebuilt_is_kept_not_swallowed():
    """An unregistered league is a finding for `find_superseded` to report, not
    a reason for `predict` to stop seeing the fixture."""
    registry = load_registry()
    orphan = dict(_fixture("nowhere:2026-08-30:a:b", "A"), league_key="nowhere")
    assert reconcile.drop_superseded_duplicates([orphan], "nowhere", registry) == [
        orphan
    ]


def test_the_quarantine_advisory_names_the_predictions_it_will_strand():
    """The one operation in this codebase that deletes rows, and it had no test.

    `quarantine` removes `odds_quotes`, `event_provider_ids` and `events`. It
    does NOT remove `predictions`, correctly - a row saying what was believed
    and at what price stays true whatever happens to the event under it, and
    Section 22 wants that record intact.

    The consequence is what needed saying, because it is invisible afterwards.
    Once the event row is gone those predictions join to nothing: `settle`
    counts them pending forever, and the overdue counter added the same day
    CANNOT see them, because it reads `commence_time` off the event and
    deliberately refuses to call an unknown kickoff a late one. So the warning
    belongs at the decision, not only in the log written after it.
    """
    stale = Superseded(
        event_key="la_liga:2026-08-30:celtavigo:valencia",
        rebuilt_key="la_liga:2026-08-30:celta:valencia",
        home_team="Celta Vigo",
        away_team="Valencia",
        commence_time=datetime(2026, 8, 30, 19, 0, tzinfo=UTC),
        quotes=1007,
        last_quote=datetime(2026, 8, 26, 3, 0, tzinfo=UTC),
        reason="team alias resolves to a different canonical name",
        predictions=57,
    )

    text = render("la_liga", [stale], [])

    assert "--quarantine archives all of the above" in text
    assert "57 prediction(s) above are KEPT, not deleted" in text
    assert "invisible to the overdue" in text


def test_a_report_with_nothing_stranded_does_not_warn_about_it():
    """A warning that always fires is one nobody reads."""
    clean = Superseded(
        event_key="la_liga:2026-08-30:celtavigo:valencia",
        rebuilt_key="la_liga:2026-08-30:celta:valencia",
        home_team="Celta Vigo",
        away_team="Valencia",
        commence_time=datetime(2026, 8, 30, 19, 0, tzinfo=UTC),
        quotes=10,
        last_quote=None,
        reason="team alias resolves to a different canonical name",
        predictions=0,
    )
    text = render("la_liga", [clean], [])
    assert "--quarantine archives" in text
    assert "KEPT, not deleted" not in text


def test_an_event_under_an_unknown_league_is_reported_somewhere():
    """`find_superseded` claims to catch these and structurally cannot.

    Its docstring: "rows whose league_key is not the canonical one are caught
    too: they cannot even be looked up in the registry, which is itself the
    finding". Its query is `WHERE e.league_key = %s OR e.event_key LIKE
    '%<league>%'`, and an event under a league the registry does not know
    matches neither - on any invocation, for any league.

    Measured 2026-08-28: nine EPL fixtures sit under
    `soccer-england-premier-league` (cloudbet's competition key, used as a
    league key by an early run) with 6,457 quotes between them, and `reconcile`
    on all nine leagues reported none of them. `soccer-england-premier-league`
    does not contain the substring `epl`.
    """
    stranded = Superseded(
        event_key="soccer-england-premier-league:2026-08-22:hullcity:manutd",
        rebuilt_key="<unknown league>",
        home_team="Hull City",
        away_team="Manchester United",
        commence_time=NOW,
        quotes=201,
        last_quote=NOW,
        reason="league 'soccer-england-premier-league' is not in the registry",
    )

    out = render("epl", [], [], unregistered=[stranded])

    assert "1 event(s) under a league the registry does not know" in out
    assert "201 quotes" in out
    assert "every stored epl event rebuilds to its own key" in out, (
        "the per-league verdict must say which league, or it reads as "
        "contradicting the block above it"
    )
