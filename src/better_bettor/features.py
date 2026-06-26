"""Feature store for the 1X2 market (Section 8).

The one property this module exists to guarantee is **no look-ahead**. Section 3
calls point-in-time honesty the thing that separates a backtest from a fantasy,
and the usual way it is lost is subtle: a rolling average computed over the
whole frame, an Elo table built from the finished season, a "team strength"
column fitted on data that includes the match being predicted.

So the construction is structural rather than careful. `build_features` walks
matches in kickoff order and, for each one, emits a row from state accumulated
*only* from matches that had already finished — then updates that state with the
result. A future match cannot influence an earlier row because it has not been
seen yet when that row is written. Reordering the loop is the only way to break
it, and that is a visible change rather than a silent one.

Two odds-derived features need their timing stated explicitly, because they are
easy to misuse:

  - `market_prob_*` comes from the **opening** price. Available to anyone before
    the match, so it is a legitimate feature.
  - `closing_prob_*` / `drift_*` involve the closing price, known only at
    kickoff. Legitimate for a bet placed *at* the close, look-ahead for a bet
    placed at the open. Which a backtest may use is the backtest's decision, so
    they are emitted under names that say so and never blended into the rest.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from better_bettor.odds import remove_vig


@dataclass(frozen=True)
class MarketDefinition:
    """What a market is, as data (Section 6's model-factory pattern).

    Two markets is where hand-building each one starts to duplicate itself, so
    the difference between them lives here rather than in branches through the
    pipeline. Adding Both Teams To Score is another entry, not another copy of
    the feature store.

    **A market's line is not always a property of the market.** Over/Under 2.5
    carries one `point` for every match; an Asian handicap's line is set per
    fixture, and the archive holds 28 distinct ones from -3.75 to +3. So `point`
    here is the market's line *where it has a fixed one*, and
    `line_is_per_fixture` says it does not - in which case the line arrives with
    the row and `label_for` must be given it.

    `label_for` returns **None for a line it cannot label cleanly**, which is
    the second half of the item-8 finding made structural. An Asian handicap
    settles in five states - win, half-win, push, half-loss, loss - and only a
    HALF line (+/-0.5, +/-1.5, ...) collapses to the two that a label and
    `settlements.result` can express. An integer line pushes; a quarter line
    splits the stake. Both are refused here rather than filtered by a WHERE
    clause somewhere upstream, because a filter is something a caller can
    forget and 52% of the archive's AH rows are quarter-lines - forgetting it
    mislabels the majority of the training data silently.

    So the model factory scales cleanly to fixed-line markets, and to the
    subset of a variable-line market that settles in two states. The rest of
    the handicap archive needs a settlement model with fractional results,
    which `settlements.result` does not have.
    """

    key: str  # the market_key as stored in historical_odds
    outcomes: tuple[str, ...]  # the publisher's outcome names, in order
    labels: tuple[str, ...]  # our label alphabet, aligned to `outcomes`
    point: float | None = None  # the line, where the MARKET has a fixed one
    # Whether the line belongs to the fixture instead. When true, `point` is
    # None and every caller that needs a line must carry one alongside the row.
    line_is_per_fixture: bool = False

    def label_for(
        self, home_goals: int, away_goals: int, point: float | None = None
    ) -> str | None:
        """The settled label, or None if this line has no clean binary one.

        None is a real answer and not an error: a handicap at an integer line
        pushes and at a quarter line splits the stake, and neither is
        expressible as one of `labels`. Callers drop such rows rather than
        guessing a side for them.
        """
        line = self.point if point is None else point
        if self.key == MATCH_ODDS:
            if home_goals > away_goals:
                return "H"
            return "A" if away_goals > home_goals else "D"
        if self.key == TOTALS:
            # The publisher's 2.5 lines cannot push, so there is no third state.
            return "O" if home_goals + away_goals > line else "U"
        if self.key == ASIAN_HANDICAP:
            if not _is_half_line(line):
                return None
            # The handicap is stated from the home side, as football-data ships
            # it: a favourite carries a negative line. A half line makes the
            # margin a non-zero half-integer, so there is no third state.
            return "H" if home_goals - away_goals + line > 0 else "A"
        raise ValueError(f"no label rule for market {self.key!r}")


MATCH_ODDS = "h2h"
TOTALS = "totals"
ASIAN_HANDICAP = "asian_handicap"


def _is_half_line(line: float | None) -> bool:
    """Whether a handicap line settles in exactly two states.

    True only for +/-0.5, +/-1.5 and so on. An integer line can push and a
    quarter line splits the stake, and the archive's lines are all multiples of
    0.25, so doubling them is exact in binary and needs no tolerance.
    """
    if line is None:
        return False
    doubled = line * 2
    return doubled == int(doubled) and int(doubled) % 2 != 0


MARKETS = {
    MATCH_ODDS: MarketDefinition(
        key=MATCH_ODDS, outcomes=("Home", "Draw", "Away"), labels=("H", "D", "A")
    ),
    TOTALS: MarketDefinition(
        key=TOTALS, outcomes=("Over", "Under"), labels=("O", "U"), point=2.5
    ),
    # The first variable-line market. Half lines only, and that is enforced by
    # `label_for` returning None elsewhere rather than by a filter here.
    ASIAN_HANDICAP: MarketDefinition(
        key=ASIAN_HANDICAP,
        outcomes=("Home", "Away"),
        labels=("H", "A"),
        line_is_per_fixture=True,
    ),
}

# Kept for callers that predate the market parameter.
OUTCOMES = MARKETS[MATCH_ODDS].outcomes

# The sharpest line in this archive and the Section 19 CLV reference, so it is
# the benchmark the model is measured against rather than just another book.
#
# "Sharpest" is measured, not assumed. De-vigged opening h2h log loss on the
# 41,973 matches every one of the six archive books priced in full - like for
# like, so no book is flattered by skipping the hard fixtures:
#
#     pinnacle 0.9989 | vcbet 0.9994 | bet365 0.9995
#     bwin 1.0003 | williamhill 1.0004 | interwetten 1.0015
#     six-book CONSENSUS 0.9996
#
# Two things follow. Pinnacle wins, so the choice below is right. And the whole
# spread from sharpest to dullest is 0.0026 - far inside the ~0.008-0.012 vig
# per outcome - which is why there is no per-book bias worth betting.
#
# The third is about this module: the six-book consensus scores 0.9996, WORSE
# than Pinnacle alone. `consensus_prob_*` is used anyway because Pinnacle is not
# on the live board at all (Phase 3), so the consensus is what survives the trip
# to production. The price of that substitution is 0.0007 log loss - about 5% of
# the model's 0.0134 gap to the market on EPL h2h, so it is not the explanation
# for the gap.
BENCHMARK_BOOK = "pinnacle"

# football-data.co.uk ships Max/Avg columns that are aggregates over the real
# books. Treating them as books would double-weight the consensus they compute.
AGGREGATE_BOOK_PREFIX = "market_"

# Elo constants. K is deliberately modest: a league season is ~38 matches, so a
# large K makes the rating chase single results. HOME_ADVANTAGE is in Elo points
# and is roughly the historical home edge in English league football.
ELO_START = 1500.0
ELO_K = 20.0
ELO_HOME_ADVANTAGE = 60.0

# How many recent matches feed the form window. Five is about a month of
# fixtures — long enough to mean something, short enough to still be "current".
FORM_WINDOW = 5

# A team with no history has no form. Reporting that as zero would be
# indistinguishable from a team that genuinely drew every match (Section 2:
# insufficient data is reported as insufficient, never proxied).
INSUFFICIENT = None

# Tried and rejected, recorded so it is not re-derived: opponent-adjusted form.
# Each team carried a five-match window of (result - Elo expectation), so three
# wins over the bottom three and three over the top three stop being the same
# number. On EPL h2h it scored 0.9746 added alongside `form_points_*`, and
# 0.9745 replacing them, against a 0.9739 baseline and a 0.9556 market. Worse
# both ways. The reason is visible in the construction: Elo already encodes
# opponent strength, and elo_diff already carries it into the model, so the new
# column is that same signal re-expressed over five matches plus the noise of
# five matches. It buys variance and no information. A version worth trying
# later would adjust over a much longer window, or against a strength estimate
# the model does not already have.
#
# Tried and rejected, recorded so it is not re-derived: rolling shot, shot-on-
# target and corner form from match_results.stats. As ten separate columns it
# scored 0.9946 on EPL h2h against a 0.9837 baseline; collapsed to four
# for/against differentials, 0.9865. On totals, 0.7109 against 0.7103. So shot
# volume adds nothing over Elo, goal form and the opening price at this sample
# size — the market has already priced it, and the extra correlated inputs buy
# variance. Worth revisiting only with materially more history, or as a fitted
# goal-expectation model rather than raw counts.


@dataclass
class _TeamState:
    """What we knew about a team immediately before its next match."""

    elo: float = ELO_START
    played: int = 0
    recent_points: deque[int] = field(default_factory=lambda: deque(maxlen=FORM_WINDOW))
    recent_scored: deque[int] = field(default_factory=lambda: deque(maxlen=FORM_WINDOW))
    recent_conceded: deque[int] = field(default_factory=lambda: deque(maxlen=FORM_WINDOW))
    last_kickoff: datetime | None = None


@dataclass(frozen=True)
class FeatureRow:
    """One match, as it looked before kickoff, plus the outcome it settled to."""

    event_key: str
    league_key: str
    kickoff: datetime
    home_team: str
    away_team: str
    features: dict[str, float | None]
    label: str  # one of the market definition's `labels`
    # The fixture's line, for a market whose line is per fixture. None
    # otherwise, which is not the same as a line of zero.
    point: float | None = None


def build_features(
    matches: list[dict[str, Any]],
    odds_by_event: dict[str, dict[str, dict[str, float | None]]] | None = None,
    *,
    min_history: int = FORM_WINDOW,
    market: str = MATCH_ODDS,
    benchmark: str = BENCHMARK_BOOK,
) -> list[FeatureRow]:
    """Turn match records into point-in-time feature rows.

    `matches` must carry event_key, league_key, kickoff, home_team, away_team,
    home_goals, away_goals. `odds_by_event` maps event_key -> outcome ->
    {"open": price, "close": price}; a match with no odds still produces a row,
    with the market features absent rather than filled in.

    Matches played before both teams have `min_history` prior results still build
    state but are not emitted — a form feature over two matches is noise wearing
    a feature's clothes.
    """
    rows, _state = _accumulate(
        matches,
        odds_by_event or {},
        min_history=min_history,
        definition=MARKETS[market],
        benchmark=benchmark,
    )
    return rows


def _accumulate(
    matches: list[dict[str, Any]],
    odds_by_event: dict[str, dict[str, dict[str, float | None]]],
    *,
    min_history: int,
    definition: MarketDefinition,
    benchmark: str,
) -> tuple[list[FeatureRow], dict[str, _TeamState]]:
    """Walk the history once, returning the rows *and* the state left behind.

    The state is the only thing an upcoming fixture needs and the only thing
    `build_features` used to throw away: everything known about both teams after
    the last finished match and before the next one. Extracted rather than
    duplicated, because a second walk written separately is a second place for
    the ordering guarantee above to be broken — and the second one would be
    broken silently, since an unplayed match has no result to contradict.
    """
    state: dict[str, _TeamState] = defaultdict(_TeamState)
    rows: list[FeatureRow] = []

    # Sorted here rather than trusted from the caller: the whole guarantee below
    # rests on this order, so it is established where it can be seen.
    for match in sorted(matches, key=lambda m: (m["kickoff"], m["event_key"])):
        home_key, away_key = match["home_team"], match["away_team"]
        home, away = state[home_key], state[away_key]

        # The line rides on the match for a variable-line market, and is None
        # for every other one. `label_for` is the single place that decides
        # whether it can be labelled at all.
        point = match.get("point") if definition.line_is_per_fixture else None
        label = definition.label_for(
            int(match["home_goals"]), int(match["away_goals"]), point
        )
        if label is not None and home.played >= min_history and away.played >= min_history:
            rows.append(
                FeatureRow(
                    event_key=match["event_key"],
                    league_key=match["league_key"],
                    kickoff=match["kickoff"],
                    home_team=home_key,
                    away_team=away_key,
                    features={
                        **_team_features(home, away, match["kickoff"]),
                        **_market_features(
                            odds_by_event.get(match["event_key"], {}), definition, benchmark
                        ),
                    },
                    label=label,
                    point=point,
                )
            )

        # State is updated only after the row is written. This ordering IS the
        # no-look-ahead guarantee.
        _apply_result(home, away, match)

    return rows, state


def _team_features(
    home: _TeamState, away: _TeamState, kickoff: datetime
) -> dict[str, float | None]:
    return {
        "elo_home": home.elo,
        "elo_away": away.elo,
        "elo_diff": home.elo + ELO_HOME_ADVANTAGE - away.elo,
        "elo_expectation_home": _elo_expectation(home.elo + ELO_HOME_ADVANTAGE, away.elo),
        "form_points_home": _mean(home.recent_points),
        "form_points_away": _mean(away.recent_points),
        "form_goals_scored_home": _mean(home.recent_scored),
        "form_goals_scored_away": _mean(away.recent_scored),
        "form_goals_conceded_home": _mean(home.recent_conceded),
        "form_goals_conceded_away": _mean(away.recent_conceded),
        "rest_days_home": _rest_days(home.last_kickoff, kickoff),
        "rest_days_away": _rest_days(away.last_kickoff, kickoff),
        "matches_played_home": float(home.played),
        "matches_played_away": float(away.played),
    }


def _market_features(
    by_book: dict[str, dict[str, dict[str, float | None]]],
    definition: MarketDefinition,
    benchmark: str = BENCHMARK_BOOK,
) -> dict[str, float | None]:
    """Everything the odds themselves say, at three levels (Section 8).

    1. The benchmark book's de-vigged opening price. Pinnacle by default, being
       the sharpest line in this archive and the Section 19 CLV reference.
    2. The consensus and dispersion across the real books. Where books disagree
       a lot, the price is less informative than its precision suggests; where
       they agree, it is more.
    3. The benchmark's deviation from that consensus, and the best price anyone
       offered — because a bet is placed at the best available price, not at the
       average, and the gap between the two is where an edge would live.

    The vig is removed at every level: a raw implied probability is inflated by
    the book's margin, and by how much varies between books and matches, so
    feeding raw numbers in teaches the model the margin as if it were signal.
    """
    features: dict[str, float | None] = {}

    reference = by_book.get(benchmark, {})
    opening = [reference.get(name, {}).get("open") for name in definition.outcomes]
    closing = [reference.get(name, {}).get("close") for name in definition.outcomes]
    open_fair = _fair_probabilities(opening)
    close_fair = _fair_probabilities(closing)

    # One de-vigged opening set per real book. The publisher's Max/Avg columns
    # are aggregates of these, so counting them as books would double-weight the
    # very consensus being measured.
    peers = [
        fair
        for book, prices in by_book.items()
        if not book.startswith(AGGREGATE_BOOK_PREFIX)
        and (fair := _fair_probabilities(
            [prices.get(name, {}).get("open") for name in definition.outcomes]
        ))
        is not None
    ]

    for i, name in enumerate(definition.outcomes):
        key = name.lower()
        features[f"market_prob_{key}"] = None if open_fair is None else open_fair[i]
        features[f"closing_prob_{key}_at_kickoff"] = (
            None if close_fair is None else close_fair[i]
        )
        features[f"drift_{key}_open_to_close"] = (
            None if open_fair is None or close_fair is None else close_fair[i] - open_fair[i]
        )

        column = [fair[i] for fair in peers]
        consensus = _mean_of(column)
        features[f"consensus_prob_{key}"] = consensus
        features[f"consensus_spread_{key}"] = _spread(column)
        # Positive means the benchmark rates this outcome higher than the field
        # does. That disagreement is the outlier signal, not the price itself.
        features[f"benchmark_vs_consensus_{key}"] = (
            None if consensus is None or open_fair is None else open_fair[i] - consensus
        )

    features["market_overround_open"] = _overround(opening)
    features["books_priced"] = float(len(peers)) if peers else INSUFFICIENT
    # What the best price on offer implies, before de-vigging: taking the best
    # of several books strips much of the margin on its own, which is why the
    # sum across outcomes can fall below one.
    best = _best_prices(by_book, definition)
    features["best_price_overround"] = (
        None if best is None else sum(1.0 / p for p in best) - 1.0
    )
    # The actual decimal price a bet would have been struck at. Kept as a
    # feature so the backtest can compute expected value and realised return
    # without going back to the database — Section 19 is graded on unit ROI,
    # not on log loss.
    for i, name in enumerate(definition.outcomes):
        features[f"best_price_{name.lower()}"] = None if best is None else best[i]
    return features


def _best_prices(
    by_book: dict[str, dict[str, dict[str, float | None]]], definition: MarketDefinition
) -> list[float] | None:
    best: list[float] = []
    for name in definition.outcomes:
        prices = [
            price
            for book, outcomes in by_book.items()
            if not book.startswith(AGGREGATE_BOOK_PREFIX)
            and (price := outcomes.get(name, {}).get("open")) is not None
            and price > 1.0
        ]
        if not prices:
            return None
        best.append(max(prices))
    return best


def _mean_of(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else INSUFFICIENT


def _spread(values: list[float]) -> float | None:
    """Population standard deviation across books. A single book has no spread,
    which is not the same as books agreeing perfectly."""
    if len(values) < 2:
        return INSUFFICIENT
    mean = sum(values) / len(values)
    return (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5


# Above this, the three prices are not a book (Section 4's structural sanity).
#
# `remove_vig` normalises whatever it is given to sum to one, so a set of
# prices implying 265% is de-vigged into confident-looking probabilities and
# averaged into `consensus_prob_*` at the same weight as a real book. That
# feature is the model's single most important input and the baseline every
# edge is computed against, so an incoherent contributor is a money-shaped
# defect from Phase B rather than a cosmetic one.
#
# It is the exchanges, and it is measured. On one live tick, per book:
#
#   every traditional book   overround 1.05-1.135, ZERO implausible
#   betfair_ex_uk            1.320, 1.475, 1.708, 1.794, 2.105, 2.655
#   smarkets                 1.160, 1.168  (a thin EFL market, plausible)
#
# An exchange quotes best-available, so an unmatched selection sits at the far
# end of the ladder and the three "prices" stop being one market. The bound
# separates those six from everything legitimate with room on both sides.
#
# 1.30 rather than something tighter, because the archive says so: of 463,051
# complete h2h books it excludes SEVEN (4 williamhill, 1 each bwin/vcbet/
# interwetten - anomalies in their own right), and the benchmark book's own
# maximum is 1.113. So training data is untouched to five decimal places and
# `market_prob_*` cannot be affected at all. A bound at 1.15 would have taken
# 442 archive books, some of them real 2000s margins on lower-league fixtures.
#
# Dropped, not repaired: a book we cannot read is one we have not observed, and
# `books_priced` falls by one - which `predict` already reports when it takes a
# fixture below the three-book minimum.
MAX_PLAUSIBLE_OVERROUND = 1.30


def _fair_probabilities(prices: list[float | None]) -> list[float] | None:
    """None unless every outcome was priced, and priced coherently.

    A partially priced market cannot be de-vigged: the margin is a property of
    the complete book, and normalizing over two of three outcomes invents a
    probability. An IMPLAUSIBLE margin is the same failure wearing a complete
    set of numbers - see `MAX_PLAUSIBLE_OVERROUND`.
    """
    if any(p is None or p <= 1.0 for p in prices):
        return None
    if sum(1.0 / float(p) for p in prices) > MAX_PLAUSIBLE_OVERROUND:
        return None
    return remove_vig([float(p) for p in prices])


def _overround(prices: list[float | None]) -> float | None:
    if any(p is None or p <= 1.0 for p in prices):
        return None
    return sum(1.0 / float(p) for p in prices) - 1.0


def _apply_result(home: _TeamState, away: _TeamState, match: dict[str, Any]) -> None:
    home_goals, away_goals = int(match["home_goals"]), int(match["away_goals"])
    expected_home = _elo_expectation(home.elo + ELO_HOME_ADVANTAGE, away.elo)
    scored_home = 1.0 if home_goals > away_goals else (0.5 if home_goals == away_goals else 0.0)
    delta = ELO_K * (scored_home - expected_home)
    home.elo += delta
    away.elo -= delta

    if home_goals > away_goals:
        home_points, away_points = 3, 0
    elif home_goals < away_goals:
        home_points, away_points = 0, 3
    else:
        home_points, away_points = 1, 1
    home.recent_points.append(home_points)
    away.recent_points.append(away_points)
    home.recent_scored.append(home_goals)
    away.recent_scored.append(away_goals)
    home.recent_conceded.append(away_goals)
    away.recent_conceded.append(home_goals)

    home.played += 1
    away.played += 1
    home.last_kickoff = away.last_kickoff = match["kickoff"]


def _elo_expectation(rating: float, opponent: float) -> float:
    return 1.0 / (1.0 + 10.0 ** ((opponent - rating) / 400.0))


# The longest genuine gap between two matches in one division is one
# off-season, and the pooled distribution ends there. Measured over 151,456
# rows in nine leagues:
#
#   [ 90, 105) days   1,449 rows      <- the off-season
#   [105, 120) days     330 rows
#   [120, 150) days      11 rows
#   [150, 180) days      17 rows
#   [240, 300) days       0 rows      <- an actual gap in the data
#   [400, 500) days     160 rows      <- a club that missed one whole season
#   [500,   +) days     272 rows
#
# 150 days sits above every off-season observed (the longest is ~119) and below
# the band where absences start. It is a boundary read off the data rather than
# a round number chosen for looking like one.
MAX_REST_DAYS = 150.0


def _mean(values: deque[int]) -> float | None:
    return sum(values) / len(values) if values else INSUFFICIENT


def _rest_days(last: datetime | None, kickoff: datetime) -> float | None:
    """Days since this team's previous match, or INSUFFICIENT.

    A team's first match in our history has no previous fixture. Filling in a
    typical gap would be a guess dressed as an observation.

    **A gap longer than an off-season is the same kind of absence, and used to
    be reported as an observation of rest.** The previous match is looked up
    within ONE division, so a promoted or returning club's last recorded
    fixture can be years old: Paderborn's live bundesliga row read
    `rest_days_away = 2254` (6.2 years) on 2026-08-29 while every other club on
    the board read 105, the summer break. It is not a claim that they are
    rested - they played a full season, in a division this archive does not
    carry for them.

    Two things that cost, both measured over 151,456 pooled rows in nine
    leagues:

      - **The 0.33% distorted the other 99.67%.** 501 rows exceed a normal off-season,
        with a median of 818 days and a maximum of 6,315 (17.3 years). They
        raise the pooled standard deviation from **13.66 to 94.84**, and
        `StandardScaler` divides by it - so every ordinary fixture's rest-days
        signal was compressed to roughly a seventh of its true scale by rows
        that are not rest at all.
      - **And they dominate the few they appear in.** 2,254 days is 22 standard
        deviations from the mean, 6,315 days is 66. On the Mainz v Paderborn
        totals prediction the feature contributed 47.4% of the whole gross
        push - more than the cross-book consensus - and produced the largest
        claimed edge on the entire live board.

    So the bound is INSUFFICIENT rather than a cap. Capping at a plausible
    off-season would say "they had a normal summer off", which is exactly the
    guess-dressed-as-an-observation the paragraph above refuses; None says we
    do not know how rested they are, `_fit`'s missingness indicator keeps
    "returning club" available as a signal in its own right, and Section 16
    labels it imputed rather than reporting a median as measured.

    `matches_played_*` already carries "new to this division", which is the
    information these rows really held - and CLAUDE.md's promoted/relegated
    screen segmented on exactly that column.
    """
    if last is None:
        return INSUFFICIENT
    days = (kickoff - last).total_seconds() / 86400.0
    return days if days <= MAX_REST_DAYS else INSUFFICIENT



@dataclass(frozen=True)
class UpcomingRow:
    """A fixture that has not been played, as it looks right now.

    Deliberately not a `FeatureRow` with the label left blank. A label is the
    one thing that separates a training example from a prediction request, and
    a type that can be either invites a row with no outcome to be handed to
    something that scores outcomes.
    """

    event_key: str
    league_key: str
    kickoff: datetime
    home_team: str
    away_team: str
    features: dict[str, float | None]
    # True when one of the teams has fewer than `min_history` prior results.
    # The model was trained only on matches where both did, so a prediction here
    # is out of distribution. Flagged rather than dropped: the caller decides,
    # and either way the reason is visible (Section 2).
    insufficient_history: bool


def upcoming_features(
    matches: list[dict[str, Any]],
    fixtures: list[dict[str, Any]],
    boards: dict[str, dict[str, dict[str, dict[str, float | None]]]] | None = None,
    *,
    team_alias: Callable[[str], str] | None = None,
    min_history: int = FORM_WINDOW,
    market: str = MATCH_ODDS,
    benchmark: str = BENCHMARK_BOOK,
) -> list[UpcomingRow]:
    """Feature rows for fixtures that have not kicked off yet.

    `matches` is the finished history, `fixtures` the upcoming ones (event_key,
    league_key, home_team, away_team, and a `kickoff` or `commence_time`), and
    `boards` maps event_key to the live board in the same shape the historical
    odds take.

    The team state comes from exactly the same walk that produces training rows,
    which is the property that matters: a live prediction and the backtest row
    it will one day become are built by one piece of code, so a feature can not
    mean one thing in training and another in production. That divergence is the
    classic way a backtested edge evaporates on contact with live data, and it
    is normally invisible because both halves look correct in isolation.

    Note what this does NOT do: advance state between two upcoming fixtures for
    the same team. If a club plays twice inside the horizon, the second fixture
    is featurized as though the first had not happened — which is true, because
    it has not.
    """
    definition = MARKETS[market]
    _rows, state = _accumulate(
        matches, {}, min_history=min_history, definition=definition, benchmark=benchmark
    )
    boards = boards or {}
    # `state` is keyed by the ARCHIVE's team names, because `_accumulate` walks
    # `match_results` - and those are canonical, since `backfill` resolves them
    # through the registry on the way in. A live fixture carries the PROVIDER's
    # name, which Section 3 stores verbatim on purpose.
    #
    # Looking one up with the other silently returns an empty state: zero
    # matches played, every form and Elo feature at its default, and a
    # `insufficient_history` flag that reads as a young club. It was doing that
    # for Real Sociedad, Atletico Madrid, Inter Milan, Eintracht Frankfurt and
    # every other club whose live spelling differs from the archive's - on the
    # same fixture, `villarreal` had 762 matches and `villarrealcf` had none.
    #
    # The alias layer already knows the answer; nothing was asking it here.
    resolve = team_alias or (lambda name: name)

    upcoming: list[UpcomingRow] = []
    for fixture in sorted(
        fixtures, key=lambda f: (_kickoff_of(f), f["event_key"])
    ):
        kickoff = _kickoff_of(fixture)
        home = state[resolve(fixture["home_team"])]
        away = state[resolve(fixture["away_team"])]
        upcoming.append(
            UpcomingRow(
                event_key=fixture["event_key"],
                league_key=fixture["league_key"],
                kickoff=kickoff,
                home_team=fixture["home_team"],
                away_team=fixture["away_team"],
                features={
                    **_team_features(home, away, kickoff),
                    **_market_features(
                        boards.get(fixture["event_key"], {}), definition, benchmark
                    ),
                },
                insufficient_history=(
                    home.played < min_history or away.played < min_history
                ),
            )
        )
    return upcoming


def _kickoff_of(fixture: dict[str, Any]) -> datetime:
    """The archive calls it `kickoff`, the events table calls it
    `commence_time`. Accepting both here beats renaming a column that other
    code already reads, and beats every caller remembering which is which."""
    kickoff = fixture.get("kickoff") or fixture.get("commence_time")
    if kickoff is None:
        raise KeyError(
            f"fixture {fixture.get('event_key')!r} has neither kickoff nor commence_time"
        )
    return kickoff
