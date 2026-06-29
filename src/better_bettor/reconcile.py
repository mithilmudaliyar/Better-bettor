"""Find stored events that disagree with the current registry (Sections 4, 5, 22).

    uv run python -m better_bettor.reconcile epl
    uv run python -m better_bettor.reconcile epl --quarantine

`event_key` is derived from the league, the canonical team names and the
kickoff date. All three can change *after* rows are written: a team alias is
added, a league key is corrected, a test writes a fixture-shaped row. When they
do, the stored key no longer matches the key the same fixture would be given
today, and one match starts living under two identities — which is invisible
until something reads across both and finds each half missing what the other
has.

This does not guess at which rows are wrong. For every stored event it rebuilds
the key from the stored team names through the *current* alias map and compares.
A key that rebuilds to itself is consistent; one that rebuilds to something else
is superseded, and the something else is named.

Report-only by default. `--quarantine` writes every affected row to a JSON file
first and only then deletes, so an operation that Section 22 would otherwise
make irreversible stays recoverable — the append-only trigger exists to stop
accidents, and stepping around it deliberately still has to leave evidence.
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from better_bettor.models import build_event_key
from better_bettor.registry import load_registry
from better_bettor.storage import db

QUARANTINE_DIR = Path("quarantine")


@dataclass(frozen=True)
class Superseded:
    """One stored event whose key no longer matches what it would be given."""

    event_key: str
    rebuilt_key: str
    home_team: str
    away_team: str
    commence_time: datetime
    quotes: int
    last_quote: datetime | None
    reason: str
    # Predictions logged against this key. They can never settle: `settle`
    # joins `match_results` on `event_key`, and the archive produces the
    # CANONICAL key, so a prediction under a superseded one waits for a result
    # that will arrive under a different name. Counted and printed because it
    # is the cost of leaving the residue in place, and nothing else reports it
    # - 284 of 735 prediction rows on 2026-08-27, 39% of the ledger.
    predictions: int = 0
    # True when this key received a quote in the newest ingestion tick. A
    # superseded key that is STILL being written means the split is happening
    # now and is a code bug; one that stopped is residue from before the
    # registry was corrected. Very different problems, never one count.
    #
    # Measured against the newest quote in the store rather than against the
    # wall clock. "Written in the last 24 hours" called yesterday's test rows a
    # live split simply because the session was still inside the window; "wrote
    # in the same tick as the most recent real one" cannot.
    is_live: bool = False


def rebuild_key(league_key: str, home_team: str, away_team: str, commence, registry) -> str:
    """The key this fixture would be given today, from the stored names."""
    league = registry.league(league_key)
    return build_event_key(
        league_key, league.canonical_team(home_team), league.canonical_team(away_team),
        commence,
    )


def drop_superseded_duplicates(fixtures, league_key: str, registry=None) -> list[dict]:
    """Fixture rows whose key the registry has since replaced - but only where
    the replacement is present too.

    `load_upcoming_fixtures` returns every stored event, and 161 of them across
    the nine leagues are keys no provider has written to since the aliases
    landed. They cannot be predicted on, they cannot settle, and they are
    indistinguishable in that list from a fixture that failed to convert. That
    has now cost three different readers: the fixture-to-prediction conversion
    divided by them, the recommendation panel ranked them, and `predict` emits
    one "no live price within the age bound, skipped" note per dead key on
    every tick - 19 of them on efl_champ, burying the one line that said
    `only 1 book(s) price the full market`.

    **Only where the replacement is present**, which is what makes this a
    deduplication rather than a filter. A superseded key whose canonical twin
    is not in the list is the only copy of that fixture there is, and dropping
    it would lose a fixture rather than a duplicate. The residue is left in the
    database either way: this changes what is iterated over, not what is
    stored, and the quarantine decision stays the user's.
    """
    registry = registry or load_registry()
    present = {f["event_key"] for f in fixtures}
    kept = []
    for fixture in fixtures:
        try:
            rebuilt = rebuild_key(
                league_key,
                fixture["home_team"],
                fixture["away_team"],
                fixture["commence_time"],
                registry,
            )
        except Exception:  # noqa: BLE001 - an unregistered league is not ours to judge
            kept.append(fixture)
            continue
        if rebuilt != fixture["event_key"] and rebuilt in present:
            continue
        kept.append(fixture)
    return kept


def find_superseded(conn, league_key: str, registry=None) -> list[Superseded]:
    """Every stored event for a league whose key no longer rebuilds to itself.

    Rows whose league_key is not the canonical one are caught too: they cannot
    even be looked up in the registry, which is itself the finding.
    """
    registry = registry or load_registry()
    with conn.cursor() as cur:
        latest_tick = _latest_tick_for(cur, league_key)
        cur.execute(
            """
            SELECT e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time,
                   count(q.*) AS quotes, max(q.observed_at) AS last_quote,
                   -- A scalar subquery rather than a second LEFT JOIN: joined
                   -- in, predictions and quotes would multiply each other and
                   -- both counts would be wrong in the same direction.
                   (SELECT count(*) FROM predictions p WHERE p.event_key = e.event_key)
                     AS predictions
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE (e.league_key = %s OR e.event_key LIKE %s)
              -- Synthetic rows are reported separately by find_synthetic. Left
              -- in here they would appear twice and, being recent, would raise
              -- a live-split alarm for something no provider ever wrote.
              AND e.event_key NOT LIKE 'ek-%%'
              AND e.event_key <> 'e1'
              AND e.event_key !~ 'hullcity[0-9a-f]{12}' 
            GROUP BY e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time
            ORDER BY e.commence_time
            """,
            (league_key, f"%{league_key}%"),
        )
        rows = cur.fetchall()

    found: list[Superseded] = []
    for key, stored_league, home, away, commence, quotes, last_quote, predictions in rows:
        try:
            rebuilt = rebuild_key(league_key, home, away, commence, registry)
            reason = "team alias resolves to a different canonical name"
        except Exception:  # noqa: BLE001 - an unregistered league IS the finding
            rebuilt, reason = "<unknown league>", f"league {stored_league!r} not registered"
        if stored_league != league_key:
            reason = f"stored under league {stored_league!r}, not {league_key!r}"
        elif key == rebuilt:
            continue
        found.append(
            Superseded(
                key, rebuilt, home, away, commence, quotes, last_quote, reason,
                is_live=_in_latest_tick(last_quote, latest_tick),
                predictions=predictions,
            )
        )
    return found


@dataclass(frozen=True)
class SplitFixture:
    """One real fixture living under two event keys.

    `find_superseded` cannot see this. It asks whether each stored key rebuilds
    to ITSELF - a question about one row - and both halves answer correctly,
    because each is internally consistent with an alias map that has no entry
    for either name. The docstring at the top of this module names the failure
    ("one match starts living under two identities") and the check for it was
    never written.
    """

    league_key: str
    commence_time: datetime
    #: EVERY key the fixture is stored under, best-served first - not a pair.
    #: Emitting one entry per PAIR of keys counted a fixture with five keys as
    #: ten fixtures: 209 reported across nine leagues on 2026-08-27 against 103
    #: real ones, and the same books subtracted once per pair.
    keys: tuple[str, ...]
    books: tuple[int, ...]
    #: Aligned with `keys`. Empty means nobody measured, which is why `is_live`
    #: is carried separately rather than derived here from an absence.
    last_quotes: tuple[datetime | None, ...] = ()
    clubs: tuple[tuple[str, str], ...] = ()
    #: Aligned with `keys`: was this key quoted in the most recent ingestion
    #: pass? Two or more means the fixture is splitting NOW; fewer means an
    #: alias has already merged it onto whichever key survived.
    fresh: tuple[bool, ...] = ()

    @property
    def is_live(self) -> bool:
        return sum(self.fresh) >= 2

    @property
    def lost_books_now(self) -> int:
        """What the split costs on the CURRENT board, not across all history.

        A merged component still holds its dead keys, and their books were lost
        once, years of ticks ago. Counting them in a per-tick figure turned two
        Elversberg fixtures genuinely losing 2 book prices a tick into a
        reported 23 - `lost_books` is the right number for the total and the
        wrong one for the rate.
        """
        current = [b for b, fresh in zip(self.books, self.fresh) if fresh]
        return sum(current) - max(current) if len(current) >= 2 else 0

    @property
    def lost_books(self) -> int:
        """Books the other keys contribute that the best-served one never sees.

        This is the cost, and it is not cosmetic: `predict` needs three books
        for a consensus and de-vigs whichever key it reads. A split does not
        merely duplicate a row - it takes a price out of the market.

        `sum - max`, not `min`: with three keys at 15/14/1 the largest is what
        `predict` sees and the other fifteen books are what it does not.
        """
        return sum(self.books) - max(self.books)


@dataclass(frozen=True)
class AliasSuggestion:
    """One club's two spellings, and which the archive already uses."""

    canonical: str
    alias: str
    fixtures: int
    # Whether config/registry.yaml ALREADY maps this alias to this canonical.
    # Stored events keep the spelling they were written with, so a split that
    # an alias has since merged is still two rows in the table and still
    # produces this pair. 120 of the 128 pairs on the nine leagues were of
    # that kind, and the report told a human to add every one of them.
    #
    # Carried rather than filtered out, because two questions are asked of
    # this list and they want different answers: "what should I add" wants
    # only the new ones, and "which splits could no canonical be derived for"
    # wants all of them - drop the applied pairs and every already-fixed split
    # falls into the NEITHER-spelling-in-the-archive panel and reads as a
    # human decision nobody has made.
    applied: bool = False

    @property
    def line(self) -> str:
        return f"          {self.canonical}: [{self.alias}]"


def _fold(slug: str) -> str:
    """Slug with accents stripped, for comparison only.

    `1fckoln` and `1fckoeln` are one club to a reader and two strings to a
    database. Used to RECOGNISE a split, never to build a key - event identity
    keeps whatever the canonical name gives it.
    """
    decomposed = unicodedata.normalize("NFKD", slug)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _same_club(a: str, b: str) -> bool:
    """Whether two team slugs are spellings of one club.

    Containment after accent-folding, which is what every observed split looks
    like: one provider's long name against another's short one - `vfbstuttgart`
    against `stuttgart`, `celticglasgow` against `celtic`, `estactroyes`
    against `troyes`. It will not catch two spellings that share no substring,
    and that is the honest limit: this finds splits, it does not prove none
    remain.
    """
    x, y = _fold(a), _fold(b)
    if x == y or x in y or y in x:
        return True
    # Containment misses a long form that is not a superset: `hearts` against
    # `heartofmidlothianfc` share `heart` and neither contains the other, so
    # that split was invisible to both checks rather than merely unsuggested.
    #
    # A shared prefix is a much weaker signal and is deliberately NOT enough on
    # its own - `manchestercity` and `manchesterunited` share ten characters.
    # It is safe only because a split additionally requires the same kickoff
    # AND the other team to match too, and everything it finds is routed to the
    # review bucket rather than suggested.
    shared = 0
    for left, right in zip(x, y, strict=False):
        if left != right:
            break
        shared += 1
    return shared >= _MIN_SHARED_PREFIX and shared >= len(min(x, y, key=len)) * 0.8


# Long enough that two clubs sharing a city name do not collide on it alone.
_MIN_SHARED_PREFIX = 5


def _archive_slugs(cur, league_key: str) -> set[str]:
    cur.execute(
        """
        SELECT DISTINCT split_part(event_key, ':', 3) FROM match_results
        WHERE event_key LIKE %s
        UNION
        SELECT DISTINCT split_part(event_key, ':', 4) FROM match_results
        WHERE event_key LIKE %s
        """,
        (f"{league_key}:%", f"{league_key}:%"),
    )
    return {slug for (slug,) in cur.fetchall()}


def find_split_fixtures(conn, league_key: str) -> list[SplitFixture]:
    """Fixtures stored under two keys, newest first.

    Same league and the same kickoff instant, with both teams recognisable as
    one club. Kickoff equality is what makes containment safe to lean on: two
    different fixtures in a league rarely start at the same second, and
    practically never with both team names substrings of each other's.

    **Pairs are how a split is DETECTED and not how it is counted.** A fixture
    stored under five keys yields ten pairs, and emitting one entry per pair
    reported it as ten split fixtures whose costs were then summed - 209
    "fixtures" across nine leagues on 2026-08-27 against 103 real ones, with
    the same book prices subtracted up to ten times. The pairs are unioned
    into one entry per fixture before anything counts them.

    **And whether the split is still HAPPENING is asked, not assumed.** This
    module already knows how to tell a live key from residue -
    `_in_latest_tick` - and `find_superseded` has used it since it was written.
    The split check, which reports the larger number, never called it. Of the
    103 real splits above, **101 were residue from before the aliases landed
    and 2 were still splitting on every tick** (both Elversberg). A report
    that shouts 209 when 2 are actionable buries the two.
    """
    with conn.cursor() as cur:
        latest_tick = _latest_tick_for(cur, league_key)
        cur.execute(
            """
            SELECT e.event_key, e.home_team, e.away_team, e.commence_time,
                   count(DISTINCT q.bookmaker_key) AS books,
                   max(q.observed_at) AS last_quote
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE e.league_key = %s
            GROUP BY 1, 2, 3, 4
            ORDER BY e.commence_time DESC
            """,
            (league_key,),
        )
        rows = cur.fetchall()

    by_kickoff: dict[datetime, list[tuple]] = {}
    for row in rows:
        by_kickoff.setdefault(row[3], []).append(row)

    found: list[SplitFixture] = []
    for commence, group in by_kickoff.items():
        merged: list[dict] = []
        for i, first in enumerate(group):
            for second in group[i + 1 :]:
                a_home, a_away = first[0].split(":")[2:4]
                b_home, b_away = second[0].split(":")[2:4]
                if not (_same_club(a_home, b_home) and _same_club(a_away, b_away)):
                    continue
                clubs = {
                    pair
                    for pair, differs in (
                        ((first[1], second[1]), a_home != b_home),
                        ((first[2], second[2]), a_away != b_away),
                    )
                    if differs
                }
                _absorb(merged, {first[0], second[0]}, clubs)
        by_key = {row[0]: row for row in group}
        for component in merged:
            keys = sorted(component["keys"], key=lambda k: -by_key[k][4])
            found.append(
                SplitFixture(
                    league_key=league_key,
                    commence_time=commence,
                    keys=tuple(keys),
                    books=tuple(by_key[k][4] for k in keys),
                    last_quotes=tuple(by_key[k][5] for k in keys),
                    clubs=tuple(sorted(component["clubs"])),
                    fresh=tuple(
                        _in_latest_tick(by_key[k][5], latest_tick) for k in keys
                    ),
                )
            )
    return sorted(
        found, key=lambda f: (f.is_live, f.commence_time), reverse=True
    )


def _absorb(components: list[dict], keys: set[str], clubs: set) -> None:
    """Merge a detected pair into the component holding either of its keys.

    Two keys of one fixture are one fixture however many pairs connect them.
    """
    touching = [c for c in components if c["keys"] & keys]
    if not touching:
        components.append({"keys": set(keys), "clubs": set(clubs)})
        return
    head = touching[0]
    head["keys"] |= keys
    head["clubs"] |= clubs
    for other in touching[1:]:
        head["keys"] |= other["keys"]
        head["clubs"] |= other["clubs"]
        components.remove(other)


def alias_suggestions(
    conn, league_key: str, splits: list[SplitFixture], registry=None
) -> list[AliasSuggestion]:
    """One registry line per club, deduplicated across every split it caused.

    **Canonical is whichever spelling the ARCHIVE already uses**, so a
    prediction written today matches the result published later. A club whose
    neither spelling is in the archive is omitted rather than guessed at:
    choosing a canonical name decides event identity for every row after it,
    and this module's whole purpose is that such a choice not be made by
    accident.

    Pairs the registry has ALREADY got are marked `applied`, not dropped -
    `unresolved_team_names` learned this three hundred lines below and wrote
    down why: "a name that has SINCE been aliased is still in the table and
    would be reported as needing the alias it already has." The same sentence
    was true here and nothing acted on it, so the nine leagues suggested 128
    lines of which 120 were already in the file and 8 were not. A report whose
    every line is familiar is a report a human stops reading, which is how the
    8 stay unadded.
    """
    league = (registry or load_registry()).leagues.get(league_key)
    with conn.cursor() as cur:
        known = _archive_slugs(cur, league_key)

    counts: dict[tuple[str, str], int] = {}
    for split in splits:
        for left, right in split.clubs:
            pair = (left, right) if left <= right else (right, left)
            counts[pair] = counts.get(pair, 0) + 1

    out: list[AliasSuggestion] = []
    for (left, right), fixtures in counts.items():
        left_known = _slug_of(left) in known
        right_known = _slug_of(right) in known
        if left_known == right_known:
            continue
        canonical, alias = (left, right) if left_known else (right, left)
        out.append(
            AliasSuggestion(
                canonical,
                alias,
                fixtures,
                # Slugs, not names. Event identity is the slug - `La Coruna`
                # and `Lacoruna` are one key and two strings - so comparing
                # names reports an applied alias as outstanding whenever the
                # registry's canonical differs only in spacing or accent.
                # `unresolved_team_names` already compares slugs here.
                applied=league is not None
                and _slug_of(league.canonical_team(alias)) == _slug_of(canonical),
            )
        )
    return sorted(out, key=lambda a: (-a.fixtures, a.canonical))


def _slug_of(name: str) -> str:
    from better_bettor.models import team_slug

    return team_slug(name)


def split_already_merged(league, split: SplitFixture) -> bool:
    """Do the registry's aliases already resolve this split's spellings to one?

    A split whose two spellings are BOTH absent from the archive gets no
    suggestion - `alias_suggestions` needs exactly one side to be the archive's
    own name in order to know which is canonical - and it was therefore
    reported as a split "with NEITHER spelling in the archive", the panel that
    tells a human they must choose. That is the right answer for Elversberg,
    which the archive genuinely does not carry, and the wrong one for
    `Atletico Madrid` against `Atletico Madrid` with an accent, where the
    registry already maps both onto `Ath Madrid` and the archive has that.

    Asking the config is the difference between residue and a decision, and
    inflating the count of decisions is how the one real decision gets lost.
    """
    if league is None or not split.clubs:
        return False
    return all(
        _slug_of(league.canonical_team(left)) == _slug_of(league.canonical_team(right))
        for left, right in split.clubs
    )


@dataclass(frozen=True)
class UnresolvedTeam:
    """A live club spelling the archive will never produce.

    The second failure mode, and the quieter one. A SPLIT costs book prices and
    is at least visible as two rows. This costs SETTLEMENT: the prediction is
    written under `falkirkfc`, the result arrives under `falkirk`, the join
    finds nothing, and the prediction stays open forever. Phase A exits on
    resolved predictions, so a market can be observed indefinitely and never
    resolve a single one.

    `registry.canonical_team` names this exact risk - "the cost of that is a
    possible split event_key, which `unresolved_team_names` is there to
    surface" - and the function it names was never written. This is it.
    """

    league_key: str
    live_name: str
    live_slug: str
    # None means no archive spelling could be matched to this club. That is a
    # WEAKER finding than a match, not a safer one: the team still has no
    # history, its features are still imputed, and the system still cannot
    # settle it - all this says is that no counterpart could be guessed.
    #
    # It exists because string similarity misses the abbreviations: `qpr` and
    # `queensparkrangers`, `sheffutd` and `sheffieldunited` share nothing a
    # comparison can use, and both were absent from this report entirely while
    # their clubs sat in the Championship with no history at all. A guard that
    # only reports what it can solve is a guard with a blind spot shaped like
    # its own cleverness.
    archive_slug: str | None
    fixtures: int

    @property
    def confident(self) -> bool:
        """Whether the match is safe to apply without a human reading it.

        The safe pattern is the archive slug as a PREFIX of the live one: a
        provider has appended a suffix the archive omits - `Falkirk FC` over
        `falkirk`, `Torino FC` over `torino`, `Bologna FC` over `bologna`. A
        club is not renamed by having `FC` added to it.

        A suffix match is not safe, and one live example proves it:
        `espanyolbarcelona` contains `barcelona`, and Espanyol is not
        Barcelona. Merging those would put two clubs under one identity
        permanently and silently. `AC Milan` over `milan` is the same shape and
        is fine - which is exactly why a person has to look, because the string
        cannot tell them apart.
        """
        if self.archive_slug is None:
            return False
        return _fold(self.live_slug).startswith(_fold(self.archive_slug))

    @property
    def canonical(self) -> str | None:
        """A name that slugs to the ARCHIVE's spelling, when one was found.

        The archive is the large, immutable side: hundreds of thousands of rows
        keyed at backfill time. Making the live spelling canonical would strand
        every one of them, so the canonical has to be the archive's. Only the
        slug decides identity, so this is title-cased for readability and
        verified to slug back to the same thing.
        """
        if self.archive_slug is None:
            return None
        pretty = self.archive_slug.title()
        return pretty if _slug_of(pretty) == self.archive_slug else self.archive_slug

    @property
    def line(self) -> str:
        if self.canonical is None:
            return (
                f"    {self.live_name}  ->  no archive spelling matched "
                f"({self.fixtures} fixture(s) with no history)"
            )
        return f'          "{self.canonical}": ["{self.live_name}"]'


def unresolved_team_names(conn, league_key: str) -> list[UnresolvedTeam]:
    """Live club spellings with no archive counterpart, most fixtures first.

    A live slug that the archive has never carried is either a promoted club
    the archive genuinely does not know yet, or - far more often - one club
    under two spellings across the two sides. Only the second is fixable, and
    it is fixable only if some archive slug is recognisably the same club, so
    an unmatched name is reported and not aliased.

    **Ambiguity is refused rather than resolved.** A live name matching two
    archive slugs is left for a human: picking one decides event identity for
    every row after it.
    """
    with conn.cursor() as cur:
        known = _archive_slugs(cur, league_key)
        cur.execute(
            """
            SELECT home_team, split_part(event_key, ':', 3) AS slug, count(*)
            FROM events WHERE league_key = %s GROUP BY 1, 2
            UNION ALL
            SELECT away_team, split_part(event_key, ':', 4), count(*)
            FROM events WHERE league_key = %s GROUP BY 1, 2
            """,
            (league_key, league_key),
        )
        rows = cur.fetchall()

    seen: dict[tuple[str, str], int] = {}
    for name, slug, count in rows:
        seen[(name, slug)] = seen.get((name, slug), 0) + count

    # Stored rows keep the spelling they were written with, so a name that has
    # SINCE been aliased is still in the table and would be reported as needing
    # the alias it already has. Resolve through the registry first: the finding
    # is about the current config, not about residue the fix left behind.
    league = load_registry().leagues.get(league_key)

    out: list[UnresolvedTeam] = []
    for (name, slug), fixtures in seen.items():
        if slug in known:
            continue
        if league is not None and _slug_of(league.canonical_team(name)) in known:
            continue
        matches = [candidate for candidate in known if _same_club(slug, candidate)]
        # Exactly one match is a suggestion. Zero or several is still a
        # finding - the club has no history either way - so it is reported
        # without a counterpart rather than dropped.
        archive_slug = matches[0] if len(matches) == 1 else None
        out.append(UnresolvedTeam(league_key, name, slug, archive_slug, fixtures))
    return sorted(out, key=lambda t: (-t.fixtures, t.live_slug))


def _split_block(splits: list[SplitFixture], *, limit: int | None = None) -> list[str]:
    """One indented paragraph per fixture, every key it is stored under."""
    shown = splits if limit is None else splits[:limit]
    lines: list[str] = []
    for split in shown:
        for key, books, last in zip(
            split.keys, split.books, split.last_quotes or (None,) * len(split.keys)
        ):
            seen = "last quote never" if last is None else f"last quote {last:%Y-%m-%d}"
            lines.append(f"    {key}  ({books} book(s), {seen})")
        lines.append("")
    if limit is not None and len(splits) > limit:
        lines += [f"    ... and {len(splits) - limit} more", ""]
    return lines


def _latest_tick_for(cur, league_key: str | None = None):
    """When this LEAGUE was last quoted - not when the store was last written.

    Both callers filter their rows to one league and then measured the newest
    quote across every league, so the scope of the answer did not match the
    scope of the question. One `ingest epl --provider cloudbet` - the
    zero-quota check this project runs constantly, because cloudbet has no
    measured cap - moved the global mark 12.8 hours forward, and every other
    league's genuinely current keys fell outside the hour window at once.

    The direction it fails in is the bad one. Live splits were reclassified as
    residue, under a report that says residue "cost nothing further" - so on
    2026-08-28 `reconcile bundesliga` called all 16 splits residue while both
    Elversberg keys were written 1.5 seconds apart in the same tick, still
    losing cloudbet's price on every pass. That pair is the single open item
    in CLAUDE.md's "Known issues", and the report said there was nothing.

    A league with no quotes returns None, which `_in_latest_tick` reads as not
    fresh - correct, since there is no pass to be part of.
    """
    if league_key is None:
        cur.execute("SELECT max(observed_at) FROM odds_quotes")
    else:
        cur.execute(
            """
            SELECT max(q.observed_at)
            FROM odds_quotes q
            JOIN events e USING (event_key)
            WHERE e.league_key = %s
            """,
            (league_key,),
        )
    return cur.fetchone()[0]


def _in_latest_tick(last_quote, latest_tick, *, window_minutes: int = 60) -> bool:
    """Did this key get a quote in the same ingestion pass as the newest quote
    for its LEAGUE? An hour is wider than a pass and narrower than a day."""
    if last_quote is None or latest_tick is None:
        return False
    return (latest_tick - last_quote).total_seconds() <= window_minutes * 60


def find_unregistered(conn, registry=None) -> list[Superseded]:
    """Events whose league_key is in no registry entry at all.

    `find_superseded`'s docstring claims these are caught - "rows whose
    league_key is not the canonical one are caught too: they cannot even be
    looked up in the registry, which is itself the finding" - and its query is
    `WHERE e.league_key = %s OR e.event_key LIKE '%%<league>%%'`. An event
    stored under a league the registry does not know matches neither, on any
    invocation, so the branch that would report it is unreachable.

    Measured 2026-08-28: nine EPL fixtures are stored under
    `soccer-england-premier-league` - cloudbet's competition key used as a
    league key by an early run - and `reconcile` on all nine leagues reports
    none of them. `soccer-england-premier-league` does not contain `epl`.

    A whole-database sweep, like `find_synthetic`, because that is what the
    question is: an event belonging to no league cannot be found by asking
    about a league. Reported, never deleted - the standing decision on residue
    is the user's, and this only makes what is being decided about visible.
    """
    registry = registry or load_registry()
    known = set(registry.leagues)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.event_key, e.league_key, e.home_team, e.away_team,
                   e.commence_time, count(q.*), max(q.observed_at),
                   (SELECT count(*) FROM predictions p
                     WHERE p.event_key = e.event_key)
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE NOT (e.league_key = ANY(%s))
              AND e.event_key NOT LIKE 'ek-%%'
            GROUP BY e.event_key, e.league_key, e.home_team, e.away_team,
                     e.commence_time
            ORDER BY e.commence_time
            """,
            (sorted(known),),
        )
        rows = cur.fetchall()
    return [
        Superseded(
            event_key=key,
            rebuilt_key="<unknown league>",
            home_team=home,
            away_team=away,
            commence_time=commence,
            quotes=quotes,
            last_quote=last,
            reason=f"league {league!r} is not in the registry",
            predictions=predictions,
        )
        for key, league, home, away, commence, quotes, last, predictions in rows
    ]


def find_synthetic(conn) -> list[Superseded]:
    """Rows written by benchmarks and by tests before they were isolated.

    Matched on the markers those runs actually left — a `bench` provider, and
    event keys shaped like the test fixtures' — rather than on anything that
    could also describe a real observation. A rule that could catch a genuine
    price does not belong in a delete path.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time,
                   count(q.*), max(q.observed_at)
            FROM events e
            LEFT JOIN odds_quotes q ON q.event_key = e.event_key
            WHERE e.event_key LIKE 'ek-%' OR e.event_key = 'e1'
               OR e.event_key ~ 'hullcity[0-9a-f]{12}'
            GROUP BY e.event_key, e.league_key, e.home_team, e.away_team, e.commence_time
            """
        )
        rows = cur.fetchall()
        cur.execute("SELECT count(*) FROM odds_quotes WHERE provider = 'bench'")
        bench = int(cur.fetchone()[0])

    found = [
        Superseded(k, "<synthetic>", h, a, c, q, last, "written by a test or benchmark")
        for k, _lg, h, a, c, q, last in rows
    ]
    if bench:
        found.append(
            Superseded(
                "<provider=bench>", "<synthetic>", "", "", datetime.now(UTC), bench, None,
                "insert-benchmark rows, identified by provider rather than event",
            )
        )
    return found


def quarantine(conn, rows: list[Superseded], *, directory: Path = QUARANTINE_DIR) -> Path:
    """Archive every affected row to JSON, then delete it.

    The archive is written and flushed BEFORE anything is deleted. If the write
    fails there is nothing to recover from, because nothing has been removed
    yet — the ordering is the safety property, not the file format.

    Deleting from odds_quotes means dropping the append-only trigger for the
    duration. That is exactly the operation Section 22 wants to be impossible by
    accident, so it is done explicitly, in one transaction, only for the listed
    keys, and recorded in the validation log afterwards.

    **Predictions are archived and NOT deleted.** A prediction row says what was
    believed and at what price, which Section 22 requires to stay true; the
    events under it being wrong does not make the belief untrue. But the
    consequence has to be stated, because it is invisible afterwards: once the
    event row is gone those predictions join to nothing, so they are
    permanently unsettleable AND permanently silent - `settle` counts them as
    pending, and `settle`'s overdue counter cannot see them at all, because
    that reads `commence_time` off the event and deliberately refuses to treat
    an unknown kickoff as a late one.

    So they go into the archive file with everything else. Recoverable is the
    property that makes this operation safe to take, and it has to cover the
    rows the operation strands as well as the rows it removes.
    """
    directory.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"quarantine-{stamp}.json"

    keys = [row.event_key for row in rows if not row.event_key.startswith("<")]
    drop_bench = any(row.event_key == "<provider=bench>" for row in rows)

    with conn.cursor() as cur:
        payload = {
            "quarantined_at": stamp,
            "events": [],
            "quotes": [],
            # Stranded, not deleted - see the docstring. Archived so the file is
            # a complete record of what this operation did to the database,
            # including the part it left behind.
            "stranded_predictions": [],
        }
        if keys:
            cur.execute("SELECT to_jsonb(e) FROM events e WHERE event_key = ANY(%s)", (keys,))
            payload["events"] = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT to_jsonb(q) FROM odds_quotes q WHERE event_key = ANY(%s)", (keys,)
            )
            payload["quotes"] = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT to_jsonb(p) FROM predictions p WHERE event_key = ANY(%s)",
                (keys,),
            )
            payload["stranded_predictions"] = [r[0] for r in cur.fetchall()]
        if drop_bench:
            cur.execute("SELECT to_jsonb(q) FROM odds_quotes q WHERE provider = 'bench'")
            payload["quotes"].extend(r[0] for r in cur.fetchall())

        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

        cur.execute("ALTER TABLE odds_quotes DISABLE TRIGGER odds_quotes_append_only")
        try:
            if keys:
                cur.execute("DELETE FROM odds_quotes WHERE event_key = ANY(%s)", (keys,))
            if drop_bench:
                cur.execute("DELETE FROM odds_quotes WHERE provider = 'bench'")
        finally:
            # Re-armed even if the delete failed. Leaving the audit trail
            # writable because an error happened is the one outcome that must
            # not be possible.
            cur.execute("ALTER TABLE odds_quotes ENABLE TRIGGER odds_quotes_append_only")
        if keys:
            cur.execute("DELETE FROM event_provider_ids WHERE event_key = ANY(%s)", (keys,))
            cur.execute("DELETE FROM events WHERE event_key = ANY(%s)", (keys,))

        cur.execute(
            """
            INSERT INTO data_validation_log (provider, reason, observed, detail)
            VALUES ('reconcile', 'superseded_event_key', %s, %s)
            """,
            (
                json.dumps([r.event_key for r in rows]),
                (
                    f"quarantined {len(payload['events'])} event(s) and "
                    f"{len(payload['quotes'])} quote(s) to {path}; "
                    f"{len(payload['stranded_predictions'])} prediction(s) "
                    "left in place and archived - they can never settle and "
                    "no longer have an event to be reported against"
                ),
            ),
        )
    conn.commit()
    return path


@dataclass(frozen=True)
class ForkedName:
    """One club the archive spells two ways, where the registry picked the wrong one.

    Event keys are built from SLUGS, so `Westbrom` and `West Brom` are one
    fixture and every key-level check passes. The feature store is not: the
    team state map is keyed by the archive's raw name, and
    `state[canonical_team(name)]` silently returns an empty history when the
    canonical name is not the string `match_results` holds.

    That is how 2026-08-26's alias generation went wrong. It wrote the archive
    SLUG as the canonical name - `Qpr`, `Westbrom`, `Athmadrid`, `Parissg` -
    instead of the archive's own spelling, and every one of those clubs then
    predicted with zero matches played, default Elo and imputed form. 13 clubs
    across five leagues, 6,731 team-matches of history invisible.

    It also forks the archive going forward, which is what makes it findable:
    `cycle` backfills the current season through the same alias map, so
    `match_results` ends up holding one club under two names and the training
    walk treats them as two clubs.
    """

    league_key: str
    slug: str
    canonical: str
    archive_name: str
    archive_matches: int
    canonical_matches: int

    @property
    def line(self) -> str:
        return (
            f"    {self.canonical!r} should be {self.archive_name!r}"
            f"  ({self.archive_matches} match(es) invisible to the feature store, "
            f"{self.canonical_matches} under the registry's spelling)"
        )


def forked_names(league_key: str, counts: dict[str, int], aliases: dict[str, str]) -> list[ForkedName]:
    """Clubs the archive spells two ways, worst first.

    `counts` is team name -> matches played in this league's archive, `aliases`
    the registry's slug -> canonical map. Pure, because the question is about
    two dictionaries and testing it should not need a database.
    """
    by_slug: dict[str, list[str]] = {}
    for name in counts:
        by_slug.setdefault(_slug_of(name), []).append(name)

    found: list[ForkedName] = []
    for slug, spellings in by_slug.items():
        canonical = aliases.get(slug)
        if canonical is None or len(spellings) < 2:
            continue
        best = max(spellings, key=lambda n: counts[n])
        if best == canonical:
            continue
        found.append(
            ForkedName(
                league_key, slug, canonical, best, counts[best], counts.get(canonical, 0)
            )
        )
    return sorted(found, key=lambda f: -f.archive_matches)


def find_forked_names(conn, league_key: str, registry=None) -> list[ForkedName]:
    registry = registry or load_registry()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT t, count(*) FROM (
                SELECT home_team AS t FROM match_results WHERE league_key = %s
                UNION ALL
                SELECT away_team FROM match_results WHERE league_key = %s
            ) x GROUP BY 1
            """,
            (league_key, league_key),
        )
        counts = dict(cur.fetchall())
    return forked_names(league_key, counts, registry.league(league_key).team_aliases)


def unrecoverable_observations(conn, superseded: list[Superseded]) -> int:
    """Outcomes observed ONLY under a superseded key, so quarantining loses them.

    The raw stranded count is alarming and almost entirely redundant, and the
    difference is what makes the quarantine decision safe to take. `predict`
    re-logs every still-live fixture on every tick, so once an alias lands the
    loop starts writing the same outcomes under the CANONICAL key - and the old
    rows become duplicates of observations the ledger already holds.

    Measured on 2026-08-27, when the number was at its worst: 284 stranded
    prediction rows across nine leagues, 229 distinct outcomes, of which **223
    already had a twin under the current key and 6 did not**. So "39% of the
    ledger can never settle" is true and reads as a catastrophe, while what is
    actually at risk is six observations against a 200 bar.

    That is also why `settle` is deliberately NOT taught to resolve keys.
    Resolving would recover those six and make every one of the 223 settle
    twice - one fixture counted as several observations, which is exactly the
    row-versus-observation defect this project fixed on 2026-08-26, returning
    through a second identity instead of a second tick.
    """
    stale_keys = {row.event_key for row in superseded}
    if not stale_keys:
        return 0
    rebuilt = {row.event_key: row.rebuilt_key for row in superseded}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT event_key, market_key, outcome_name FROM predictions "
            "WHERE event_key = ANY(%s) OR event_key = ANY(%s)",
            (list(stale_keys), sorted({row.rebuilt_key for row in superseded})),
        )
        rows = cur.fetchall()
    live: set[tuple[str, str, str]] = set()
    stale: set[tuple[str, str, str]] = set()
    for key, market, outcome in rows:
        if key in stale_keys:
            stale.add((rebuilt[key], market, outcome))
        else:
            live.add((key, market, outcome))
    return len(stale - live)


def render(
    league_key: str,
    superseded: list[Superseded],
    synthetic: list[Superseded],
    splits: list[SplitFixture] | None = None,
    suggestions: list[AliasSuggestion] | None = None,
    unresolved: list[UnresolvedTeam] | None = None,
    unrecoverable: int | None = None,
    forked: list[ForkedName] | None = None,
    unregistered: list[Superseded] | None = None,
    registry=None,
) -> str:
    lines = [f"Registry reconciliation - {league_key}", ""]
    splits = splits or []
    suggestions = suggestions or []
    unresolved = unresolved or []
    forked = forked or []

    if forked:
        lost = sum(f.archive_matches for f in forked)
        lines += [
            f"  {len(forked)} club(s) are named in the registry by a spelling the",
            f"  archive does not use, hiding {lost} team-match(es) of history.",
            (
                "  Event keys are built from slugs so every key-level check passes; "
                "the feature store keys on the raw name and returns an empty history."
            ),
            "",
        ]
        lines += [f.line for f in forked]
        lines.append("")

    if splits:
        live = [split for split in splits if split.is_live]
        residue = [split for split in splits if not split.is_live]
        lines += [
            f"  {len(splits)} fixture(s) are stored under more than one event key.",
            (
                "  Each key is internally consistent, which is why the check above "
                "passes on all of them - one club, two provider spellings, no alias."
            ),
            "",
        ]
        # Live first, and counted apart. Pooled, this panel read "43 fixture(s)"
        # on a league where 2 were still splitting and 14 were residue an alias
        # had already merged - and the two that cost a price on every tick were
        # somewhere in the list. A number nobody can act on crowds out one they
        # can.
        if live:
            lost_now = sum(s.lost_books_now for s in live)
            lines += [
                f"  {len(live)} are STILL SPLITTING on the most recent tick, costing",
                f"  {lost_now} book price(s) every tick that never reach the consensus.",
                "  These are the ones to act on:",
                "",
            ]
            lines += _split_block(live)
        if residue:
            lost_then = sum(s.lost_books for s in residue)
            lines += [
                f"  {len(residue)} are no longer splitting: at most one of their keys",
                "  was quoted in the most recent pass, so an alias has already merged",
                f"  the fixture onto it. The {lost_then} book price(s) they lost were",
                "  lost before that merge and cost nothing further. The superseded",
                "  keys are what --quarantine removes.",
                "",
            ]
            lines += _split_block(residue, limit=8)

    if suggestions:
        # Only what is NOT already in the file. `unaliasable` below still reads
        # the full list, because "no canonical could be derived" is a question
        # about every split and not only about the ones still outstanding.
        missing = [s for s in suggestions if not s.applied]
        if missing:
            lines += [
                (
                    "  Add these under this league's `team_aliases` in "
                    "config/registry.yaml."
                ),
                (
                    "  Canonical is the spelling the ARCHIVE already uses, so a "
                    "prediction  written today matches the result published later:"
                ),
                "",
            ]
            lines += [suggestion.line for suggestion in missing]
            lines.append("")
        if len(missing) < len(suggestions):
            lines += [
                (
                    f"  {len(suggestions) - len(missing)} further pair(s) are "
                    "ALREADY in config/registry.yaml and are not listed: stored "
                    "events keep the"
                ),
                (
                    "  spelling they were written with, so a split an alias has "
                    "since merged still shows as two rows here."
                ),
                "",
            ]
        # NOT the `unresolved` parameter, which is a different finding: these
        # are SPLITS whose two spellings are both absent from the archive, so
        # no canonical can be derived. Shadowing the parameter here silently
        # disabled the panel below until the output was read.
        league = (registry or load_registry()).leagues.get(league_key)
        unaliasable = [
            split
            for split in splits
            if not any(
                club in (s.canonical, s.alias)
                for pair in split.clubs
                for club in pair
                for s in suggestions
            )
            and not split_already_merged(league, split)
        ]
        if unaliasable:
            lines += [
                (
                    f"  {len(unaliasable)} split(s) have NEITHER spelling in the "
                    "archive."
                ),
                (
                    "  No canonical name is suggested for those: choosing one "
                    "decides event identity for every row after it, and this "
                    "module exists so that choice is not made by accident."
                ),
                "",
            ]
    live = [row for row in superseded if row.is_live]
    stale = [row for row in superseded if not row.is_live]

    if live:
        lines += [
            f"  {len(live)} key(s) STILL RECEIVING QUOTES do not match the registry.",
            (
                "  This is a live split, not residue - the ingestion path is "
                "writing a key the registry would not build:"
            ),
        ]
        lines += [f"    {row.event_key}  ->  {row.rebuilt_key}  ({row.reason})" for row in live]
        lines.append("")

    if stale:
        lines += [
            (
                f"  {len(stale)} superseded key(s), no longer written to. "
                "Residue from before the registry was corrected:"
            ),
        ]
        stranded = sum(row.predictions for row in stale)
        if stranded:
            lines.append(
                f"  {stranded} prediction(s) are logged against these keys and can never "
                "settle - the archive publishes the result under the canonical key."
            )
            if unrecoverable is None:
                lines.append(
                    "  How many of those are unique was not measured, which is not "
                    "the same as none being unique."
                )
            else:
                lines.append(
                    f"  {unrecoverable} of them name an outcome the ledger holds "
                    "NOWHERE else. The rest are duplicates of observations logged "
                    "under the canonical key, because the loop re-predicts every "
                    "still-live fixture on every tick."
                )
        for row in stale:
            last = f"last quote {row.last_quote:%Y-%m-%d}" if row.last_quote else "no quotes"
            stuck = f", {row.predictions} stranded prediction(s)" if row.predictions else ""
            lines.append(
                f"    {row.event_key}  ->  {row.rebuilt_key}"
                f"  ({row.quotes} quotes, {last}{stuck})"
            )
        lines.append("")

    if synthetic:
        total = sum(row.quotes for row in synthetic)
        lines += [
            (
                f"  {len(synthetic)} synthetic row group(s) from tests and "
                f"benchmarks, {total} quote(s) total:"
            ),
        ]
        lines += [f"    {row.event_key}  ({row.quotes} quotes)" for row in synthetic[:8]]
        if len(synthetic) > 8:
            lines.append(f"    ... and {len(synthetic) - 8} more")
        lines.append("")

    if unregistered:
        # Not per league, because the question is not about a league: these
        # belong to none, so no invocation of `find_superseded` can reach them.
        # It claims otherwise in its own docstring, which is why they were
        # invisible on all nine leagues for six days.
        total = sum(row.quotes for row in unregistered)
        lines += [
            (
                f"  {len(unregistered)} event(s) under a league the registry "
                f"does not know, {total} quote(s) total. They can never be "
                "predicted on"
            ),
            "  or settled, and no per-league report can see them:",
            "",
        ]
        lines += [
            f"    {row.event_key}  ({row.quotes} quotes, {row.reason})"
            for row in unregistered[:5]
        ]
        if len(unregistered) > 5:
            lines.append(f"    ... and {len(unregistered) - 5} more")
        lines.append("")

    if unresolved:
        confident = [team for team in unresolved if team.confident]
        # Three groups, not two. `confident` is False both for a suffix match
        # and for no match at all, and those are different facts: one is a
        # judgment call a person has to make, the other is a club the archive
        # has never carried, where there is nothing to judge because nothing
        # was proposed. Pooling them printed "2 match only at the END of the
        # name, and A PERSON MUST READ THEM" above two rows reading `archive
        # slug None` (bundesliga, 2026-08-27) - a merge nobody suggested, and
        # a count of real decisions inflated by rows that are not decisions.
        # CLAUDE.md's own open-issues list has always separated them.
        review = [
            team
            for team in unresolved
            if not team.confident and team.archive_slug is not None
        ]
        unmatched = [team for team in unresolved if team.archive_slug is None]
        lines += [
            f"  {len(unresolved)} live club spelling(s) the archive never produces.",
            "  These do not split anything - they stop SETTLEMENT: the prediction",
            "  is written under one key, the result arrives under another, the join",
            "  finds nothing, and the prediction stays open forever.",
            "",
        ]
        if confident:
            lines += [
                f"  {len(confident)} are the archive's name plus a suffix, safe to add:",
                "",
            ]
            lines += [team.line for team in confident]
            lines.append("")
        if review:
            lines += [
                f"  {len(review)} match only at the END of the name, and A PERSON",
                "  MUST READ THEM. 'AC Milan' over 'milan' is right; 'Espanyol",
                "  Barcelona' over 'barcelona' is two clubs merged forever. The",
                "  string cannot tell them apart, so nothing is suggested:",
                "",
            ]
            lines += [
                f"    {team.live_name}  ->  archive slug {team.archive_slug!r}"
                for team in review
            ]
            lines.append("")
        if unmatched:
            lines += [
                f"  {len(unmatched)} have no archive counterpart at all - a club",
                "  the archive has never carried, usually one just promoted.",
                "  Nothing to decide here: no candidate was proposed and one",
                "  cannot be invented. The current season's backfill is what",
                "  produces a counterpart; until it does, a prediction on these",
                "  clubs has no history to learn from and cannot settle:",
                "",
            ]
            # `.line` already says exactly this. The review block above wrote
            # its own f-string and bypassed it.
            lines += [team.line for team in unmatched]
            lines.append("")

    if not superseded and not synthetic:
        # "for this league", because it is. Bare, it sat directly beneath a
        # block reporting nine events that can never be predicted on and read
        # as contradicting it - they are not superseded, they belong to no
        # league at all, which is a different fact and a different sweep.
        lines.append(
            f"  every stored {league_key} event rebuilds to its own key. "
            "Nothing to reconcile."
        )
    else:
        lines.append("  --quarantine archives all of the above to JSON, then deletes it.")
        stranded = sum(row.predictions for row in superseded)
        if stranded:
            # Said HERE, at the decision, and not only in the log afterwards.
            # Predictions are kept - a row saying what was believed and at what
            # price stays true whatever happens to the event under it - but
            # once the event is gone they join to nothing: permanently
            # unsettleable, and permanently silent, because `settle`'s overdue
            # counter reads `commence_time` off the event and refuses to call
            # an unknown kickoff a late one.
            lines += [
                (
                    f"  The {stranded} prediction(s) above are KEPT, not deleted "
                    "- a record of what was"
                ),
                (
                    "  believed stays true whatever happens to the event under "
                    "it. But with the event"
                ),
                (
                    "  gone they join to nothing: unsettleable forever, and "
                    "invisible to the overdue"
                ),
                "  count, which reads a kickoff off the event row. Archived too.",
            ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(
        description="Find stored events that disagree with the current registry."
    )
    parser.add_argument("league", help="registry league key, e.g. 'epl'")
    parser.add_argument(
        "--quarantine", action="store_true",
        help="archive the affected rows to JSON and then delete them",
    )
    parser.add_argument(
        "--include-synthetic", action="store_true", default=True,
        help="also report test/benchmark rows (on by default)",
    )
    args = parser.parse_args(argv)

    with db.connect() as conn:
        superseded = find_superseded(conn, args.league)
        synthetic = find_synthetic(conn) if args.include_synthetic else []
        splits = find_split_fixtures(conn, args.league)
        suggestions = alias_suggestions(conn, args.league, splits)
        unresolved = unresolved_team_names(conn, args.league)
        print(
            render(
                args.league, superseded, synthetic, splits, suggestions, unresolved,
                unrecoverable=unrecoverable_observations(conn, superseded),
                forked=find_forked_names(conn, args.league),
                unregistered=find_unregistered(conn),
            )
        )

        if args.quarantine:
            live = [row for row in superseded if row.is_live]
            if live:
                # Deleting the symptom of a bug that is still writing would
                # remove the evidence and change nothing.
                print(
                    f"\nREFUSED: {len(live)} key(s) are still receiving quotes. Fix the "
                    "ingestion path first - quarantining a live split deletes the "
                    "evidence and the split comes straight back."
                )
                return 1
            path = quarantine(conn, superseded + synthetic)
            print(f"\nquarantined to {path}, then deleted. Recoverable from that file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
