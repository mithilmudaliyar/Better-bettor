"""Section 3 odds normalization + Section 8 de-vigging."""

import pytest

from better_bettor.odds import (
    american_to_decimal,
    fractional_to_decimal,
    remove_vig,
    to_decimal,
)


@pytest.mark.parametrize(
    "american,expected",
    [(150, 2.5), (100, 2.0), (-200, 1.5), (-100, 2.0), (-110, 1.909091)],
)
def test_converts_american_odds_to_decimal(american, expected):
    assert american_to_decimal(american) == pytest.approx(expected, rel=1e-5)


@pytest.mark.parametrize("invalid", [0, 50, -50, 99.9])
def test_rejects_american_odds_inside_the_undefined_band(invalid):
    # There is no such thing as a +50 line; converting it would invent a price.
    with pytest.raises(ValueError, match="american odds"):
        american_to_decimal(invalid)


@pytest.mark.parametrize("frac,expected", [("5/2", 3.5), ("1/2", 1.5), ("2/1", 3.0)])
def test_converts_fractional_odds_to_decimal(frac, expected):
    assert fractional_to_decimal(frac) == pytest.approx(expected)


@pytest.mark.parametrize("bad", ["", "evens", "5/0", "-3/2"])
def test_rejects_unparseable_or_nonpositive_fractional_odds(bad):
    with pytest.raises(ValueError):
        fractional_to_decimal(bad)


def test_to_decimal_dispatches_on_explicit_format_not_a_guess():
    # 2.5 is a valid decimal price AND a plausible mistyped American one, so the
    # caller must say which it is.
    assert to_decimal(2.5, "decimal") == 2.5
    assert to_decimal(150, "american") == 2.5
    assert to_decimal("5/2", "fractional") == 3.5


def test_to_decimal_rejects_unknown_format():
    with pytest.raises(ValueError, match="unknown odds format"):
        to_decimal(2.5, "hong_kong")


def test_devig_produces_probabilities_summing_to_one():
    # A real 3-way market carries an overround: raw implied probs sum > 1.
    probs = remove_vig([2.1, 3.4, 3.5])
    assert sum(probs) == pytest.approx(1.0)
    assert probs[0] > probs[1]  # shortest price stays the most likely outcome


def test_devig_of_a_fair_market_is_a_noop():
    assert remove_vig([2.0, 2.0]) == pytest.approx([0.5, 0.5])


@pytest.mark.parametrize("bad", [[], [1.0, 2.0], [0.5]])
def test_devig_rejects_empty_or_impossible_markets(bad):
    with pytest.raises(ValueError):
        remove_vig(bad)
