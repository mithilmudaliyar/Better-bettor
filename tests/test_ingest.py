"""`ingest`, the live entry point, which had no test file at all.

23% covered, and the uncovered 77% is `ingest()` itself - the function every
tick runs. This is where the Section 4 outlier gate turned out never to have
been invoked, and where a `%` in a SQL comment silently broke the whole step
after fetching and before storing.

The fake source is a real `OddsSource` subclass rather than a stub object,
because the day's other two defects were both fixtures that were not shaped
like the thing they stood in for: a settlement stub that returned a string
where production returns a dict, and `[settled(...)] * 100`, which is one
object a hundred times and cannot exercise anything that deduplicates.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from better_bettor import ingest as ingest_module
from better_bettor.models import Event, EventStatus, OddsQuote, Provenance, SourceKind
from better_bettor.sources.base import OddsSource, SourceUnavailable

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
# A quote is observed NOW by definition, and `validate_quotes` rejects one
# stamped in the future - correctly, and it is the sanity bound that made the
# first version of this file fail. Kickoff stays a fixed future date; the
# observation is taken against the real clock, as a live one is.
OBSERVED = datetime.now(UTC)


def _provenance(provider: str) -> Provenance:
    return Provenance(
        provider=provider, kind=SourceKind.ODDS, ingested_at=OBSERVED
    )


def _event(provider: str, **over) -> Event:
    base = dict(
        event_key="epl:2026-08-29:arsenal:chelsea",
        sport_key="soccer",
        league_key="epl",
        home_team="Arsenal",
        away_team="Chelsea",
        commence_time=NOW,
        provenance=_provenance(provider),
    )
    return Event(**{**base, **over})


def _quote(provider: str) -> OddsQuote:
    return OddsQuote(
        event_key="epl:2026-08-29:arsenal:chelsea",
        league_key="epl",
        market_key="h2h",
        outcome_name="Home",
        decimal_odds=2.0,
        bookmaker_key="cloudbet",
        observed_at=OBSERVED,
        provenance=_provenance(provider),
    )


class _Source(OddsSource):
    """A real OddsSource, so the contract under test is the real contract."""

    def __init__(self, provider: str, *, events, quotes, raises=None) -> None:
        self.provider = provider
        super().__init__()
        self._events = events
        self._quotes = quotes
        self._raises = raises

    def fetch_odds(self, league_key, *, canonical_key=None, team_alias=None):
        if self._raises is not None:
            raise self._raises
        self._record_raw(endpoint=f"/{league_key}", payload={"ok": True})
        return list(self._events), list(self._quotes)


@pytest.fixture
def wired(monkeypatch):
    """Real validation and real registry; only the database is replaced."""
    written: dict[str, list] = {"events": [], "quotes": [], "issues": [], "runs": []}

    class _Conn:
        def commit(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(ingest_module.db, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(ingest_module.db, "store_raw_payload", lambda *a, **k: None)
    monkeypatch.setattr(
        ingest_module.db,
        "upsert_events",
        lambda _c, evs: written["events"].extend(evs),
    )
    monkeypatch.setattr(
        ingest_module.db,
        "insert_quotes",
        lambda _c, qs: (written["quotes"].extend(qs), len(written["quotes"]))[1],
    )
    monkeypatch.setattr(
        ingest_module.db, "consecutive_price_changes", lambda *a, **k: []
    )
    monkeypatch.setattr(
        ingest_module.db,
        "log_validation_issues",
        lambda _c, issues, **k: written["issues"].extend(issues),
    )
    monkeypatch.setattr(
        ingest_module.db,
        "record_run",
        lambda _c, **kw: written["runs"].append(kw),
    )
    return written


def _use(monkeypatch, *sources):
    by_name = {s.provider: s for s in sources}
    monkeypatch.setattr(ingest_module, "build_source", lambda p: by_name[p])
    return list(by_name)


def test_a_provider_that_is_down_is_recorded_as_failed_and_the_others_continue(
    wired, monkeypatch
):
    """A provider outage is not an empty board.

    `fetch_odds` raises rather than returning empty lists precisely so these
    stay distinguishable, and the run log has to keep them apart or a dark
    board reads as a quiet Tuesday - the failure mode this project has hit
    more than any other.
    """
    down = _Source("cloudbet", events=[], quotes=[], raises=SourceUnavailable("503"))
    up = _Source(
        "the_odds_api", events=[_event("the_odds_api")], quotes=[_quote("the_odds_api")]
    )
    names = _use(monkeypatch, down, up)

    assert ingest_module.ingest("epl", names) == 0

    outcomes = {r["provider"]: r["outcome"] for r in wired["runs"]}
    assert outcomes["cloudbet"] == "failed"
    assert outcomes["the_odds_api"] == "success"
    assert len(wired["quotes"]) == 1


def test_a_flagged_record_is_not_reported_as_a_held_back_one(
    wired, monkeypatch, capsys
):
    """Two different outcomes, and the line counted issues, which is neither.

    Not every issue rejects its record. The Section 4 price-shift gate "flags
    and never filters" by design, and an untranslatable fixture status leaves
    the event accepted - the prices are fine and only whether the match is
    still on is unknown. Reporting those as held back overstates what was
    refused, and sends a reader looking for rows that are all present.
    """
    flagged = _event("cloudbet", provider_status="POSTPONED")
    source = _Source("cloudbet", events=[flagged], quotes=[_quote("cloudbet")])

    assert ingest_module.ingest("epl", _use(monkeypatch, source)) == 0

    out = capsys.readouterr().out
    assert "flagged 1 accepted record(s)" in out
    assert "held back" not in out
    # Accepted, and the issue still reached the suspect log.
    assert wired["events"] == [flagged]
    assert len(wired["issues"]) == 1


def test_a_rejected_record_is_reported_as_held_back(wired, monkeypatch, capsys):
    """A team cannot play itself - `validate_events` refuses that one."""
    bad = _event("cloudbet", away_team="Arsenal")
    source = _Source("cloudbet", events=[bad], quotes=[])

    assert ingest_module.ingest("epl", _use(monkeypatch, source)) == 0

    out = capsys.readouterr().out
    assert "held back 1 record(s)" in out
    assert "flagged" not in out
    assert wired["events"] == []


def test_an_untranslatable_status_never_becomes_a_fixture_state(wired, monkeypatch):
    """The event is stored at the safe default, not at a guess.

    A void returns the stake, so voiding on a guess pays money out on one.
    """
    flagged = _event("cloudbet", provider_status="SOMETHING_NEW")
    ingest_module.ingest(
        "epl", _use(monkeypatch, _Source("cloudbet", events=[flagged], quotes=[]))
    )
    assert wired["events"][0].status is EventStatus.SCHEDULED


def test_no_usable_source_exits_non_zero_rather_than_reporting_a_quiet_success(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        ingest_module,
        "build_source",
        lambda p: (_ for _ in ()).throw(SourceUnavailable("no key")),
    )
    assert ingest_module.ingest("epl", ["cloudbet"]) == 1
    assert "No usable odds source" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Section 4's outlier gate, scoped to what the pipeline consumes
# --------------------------------------------------------------------------


def _priced(book: str, outcome: str, price: float, *, market="h2h") -> OddsQuote:
    return OddsQuote(
        event_key="epl:2026-08-29:arsenal:chelsea",
        league_key="epl",
        market_key=market,
        outcome_name=outcome,
        decimal_odds=price,
        bookmaker_key=book,
        observed_at=OBSERVED,
        provenance=_provenance("the_odds_api"),
    )


def test_an_exchange_ladder_is_not_a_book_the_gate_can_read():
    """A real betfair ladder from the working database, 2026-08-28.

    An exchange quotes best-available, so a selection nobody is offering sits
    at the far end of the ladder and the three numbers stop being one market:
    every one of these is 1.06-1.08, an overround of 2.81 where a book runs
    1.03-1.14. `features._fair_probabilities` already refuses them; the
    outlier gate was comparing them against their own previous ladder top and
    reporting the swing as a price move.
    """
    # 1/1.08 + 1/1.06 + 1/1.06 = 2.8127, the worst of 218 measured betfair
    # events. The worst traditional book on the same board is 1.1413.
    incoherent = ingest_module._incoherent_books(
        [
            _priced("betfair_ex_uk", "Home", 1.08),
            _priced("betfair_ex_uk", "Draw", 1.06),
            _priced("betfair_ex_uk", "Away", 1.06),
        ]
    )
    assert ("epl:2026-08-29:arsenal:chelsea", "h2h", "betfair_ex_uk") in incoherent


def test_a_traditional_book_is_read_normally():
    # williamhill on Brentford v Tottenham, overround 1.0686. A real margin
    # must not be mistaken for an unreadable one, or the gate goes blind.
    assert ingest_module._incoherent_books(
        [
            _priced("williamhill", "Home", 2.05),
            _priced("williamhill", "Draw", 3.60),
            _priced("williamhill", "Away", 3.30),
        ]
    ) == set()


def test_a_half_seen_book_is_kept_rather_than_excluded():
    """An incomplete book sums LOW, and that is the safe direction.

    This filter excludes prices that cannot be read. A book we have simply
    not seen all of is a different thing, and dropping it would silence the
    gate on partial boards - which is most of them, early.
    """
    assert ingest_module._incoherent_books(
        [_priced("williamhill", "Home", 2.05), _priced("williamhill", "Draw", 3.60)]
    ) == set()


@pytest.mark.parametrize(
    "market, point, modelled",
    [
        ("h2h", None, True),
        ("totals", 2.5, True),
        # 41 of the 52 flags the 5pp bar was calibrated to keep. The lay side
        # of an exchange is not a market this pipeline models at all.
        ("h2h_lay", None, False),
        ("soccer.anytime_goalscorer/period=ft", None, False),
        ("soccer.correct_score/period=ft", None, False),
        # The line is half the question: Over/Under 3.5 is a different market.
        ("totals", 3.5, False),
    ],
)
def test_the_gate_asks_whether_the_selection_is_one_we_model(market, point, modelled):
    assert ingest_module.is_modelled_selection(market, point) is modelled


# --------------------------------------------------------------------------
# What is durable, on a disk that is rented
# --------------------------------------------------------------------------


def _at_line(quote: OddsQuote, point: float) -> OddsQuote:
    """`OddsQuote` is a frozen pydantic model, so `dataclasses.replace` is the
    wrong tool - it raises rather than copying."""
    return quote.model_copy(update={"point": point})


def test_by_default_everything_a_provider_sends_is_stored(monkeypatch):
    """Unchanged for the machine that has the disk and wants the catalog.

    `catalog` reads these rows to answer "what could we model that we do
    not", and that is how the Asian handicap opportunity was found. The
    default must not quietly take that away.
    """
    monkeypatch.delenv(ingest_module.STORE_UNMODELLED_ENV, raising=False)

    assert ingest_module.store_unmodelled_quotes() is True


@pytest.mark.parametrize("off", ["0", "false", "FALSE", "no"])
def test_the_hosted_deployment_can_turn_it_off(monkeypatch, off):
    monkeypatch.setenv(ingest_module.STORE_UNMODELLED_ENV, off)

    assert ingest_module.store_unmodelled_quotes() is False


def test_only_selections_something_reads_survive_the_filter():
    """Measured 2026-08-28: 76% of `odds_quotes` is markets with no
    MarketDefinition and a further 5% is a modelled market at a line we do
    not model - ~30,000 rows a tick against ~5,700 anything reads. On a
    laptop that is free; on a 500 MB hosted tier it is the whole budget
    inside a month.
    """
    kept = ingest_module.consumed_quotes(
        [
            _priced("pinnacle", "Home", 2.10),
            _at_line(_priced("pinnacle", "Over", 1.90, market="totals"), 2.5),
            _priced("cloudbet", "over", 1.85, market="soccer.correct_score/period=ft"),
            _priced("cloudbet", "home", 1.95, market="soccer.anytime_goalscorer/period=ft"),
        ]
    )

    assert [q.market_key for q in kept] == ["h2h", "totals"]


def test_the_line_is_part_of_what_counts_as_consumed():
    """Over 2.5 is modelled and Over 3.5 is a different market - the same
    half of the question the outlier gate had to learn."""
    kept = ingest_module.consumed_quotes(
        [
            _at_line(_priced("pinnacle", "Over", 1.90, market="totals"), 2.5),
            _at_line(_priced("pinnacle", "Over", 3.20, market="totals"), 3.5),
        ]
    )

    assert [q.point for q in kept] == [2.5]
