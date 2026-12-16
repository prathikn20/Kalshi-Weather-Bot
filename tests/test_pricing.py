"""Integer partitions and pure probability arithmetic."""

from math import erf, fsum, sqrt
from types import SimpleNamespace

import pytest

from kwb.eval.scoring import ranked_probability_score
from kwb.pricing import bracket_from_market, fair_values, ordered_brackets
from kwb.schemas import Bracket


def brackets():
    return [
        Bracket(ticker=str(i), lower=lo, upper=hi)
        for i, (lo, hi) in enumerate(
            [(None, 65), (66, 67), (68, 69), (70, 71), (72, 73), (74, None)]
        )
    ]


class Normal:
    def cdf(self, x):
        return (1 + erf((x - 70) / (3 * sqrt(2)))) / 2


def test_fair_values_are_pure_and_cover_every_integer_once_without_normalizing():
    bs = brackets()
    before = [b.model_dump() for b in bs]
    first = fair_values(Normal(), bs)
    assert first == fair_values(Normal(), list(reversed(bs)))
    assert abs(fsum(first.values()) - 1) < 1e-9
    assert [b.model_dump() for b in bs] == before
    for high in range(-100, 200):
        assert (
            sum(
                (b.lower is None or high >= b.lower) and (b.upper is None or high <= b.upper)
                for b in bs
            )
            == 1
        )
    with pytest.raises(ValueError):
        bs[0].ticker = "changed"

    # A broken CDF supplies inconsistent values at the repeated shared bounds.
    class Nonconserving:
        def __init__(self):
            self.values = iter([0.1, 0.11, 0.3, 0.31, 0.5, 0.51, 0.7, 0.71, 0.9, 0.91])

        def cdf(self, x):
            if x == float("-inf"):
                return 0.0
            if x == float("inf"):
                return 1.0
            return next(self.values)

    with pytest.raises(ValueError, match="sum to one"):
        fair_values(Nonconserving(), bs)


@pytest.mark.parametrize(
    "bad", ["gap", "overlap", "lower_tail", "upper_tail", "duplicate", "misplaced_tail"]
)
def test_gaps_overlaps_duplicate_tickers_and_missing_tails_raise(bad):
    bs = brackets()
    if bad == "gap":
        bs[1] = Bracket(ticker="1", lower=67, upper=67)
    elif bad == "overlap":
        bs[1] = Bracket(ticker="1", lower=65, upper=67)
    elif bad == "lower_tail":
        bs = bs[1:]
    elif bad == "upper_tail":
        bs = bs[:-1]
    elif bad == "duplicate":
        bs[1] = Bracket(ticker="0", lower=66, upper=67)
    else:
        bs[2] = Bracket(ticker="2", lower=68, upper=None)
    with pytest.raises(ValueError):
        fair_values(type("Point", (), {"cdf": lambda self, x: float(x >= 70)})(), bs)


def test_strict_temperature_tails_convert_to_inclusive_integer_bounds():
    base = {
        "ticker": "tail",
        "lower_bound_f": 79,
        "upper_bound_f": None,
        "lower_inclusive": False,
        "upper_inclusive": False,
    }
    assert bracket_from_market(SimpleNamespace(**base)).lower == 80
    base.update(lower_bound_f=None, upper_bound_f=72)
    assert bracket_from_market(SimpleNamespace(**base)).upper == 71
    assert ordered_brackets(brackets())[0].lower is None


def test_ranked_probability_score_averages_the_ordered_cumulative_threshold_errors():
    probabilities = {"cold": 0.2, "middle": 0.5, "hot": 0.3}
    assert ranked_probability_score(
        probabilities, "middle", ordered_tickers=["cold", "middle", "hot"]
    ) == pytest.approx((0.2**2 + 0.3**2) / 2)
    assert ranked_probability_score({"a": 0.0, "b": 1.0}, "b", ordered_tickers=["a", "b"]) == 0
    for ordering in [
        ["cold", "middle"],
        ["cold", "middle", "middle"],
        ["cold", "middle", "hot", "extra"],
    ]:
        with pytest.raises(ValueError):
            ranked_probability_score(probabilities, "middle", ordered_tickers=ordering)


def test_invalid_cdf_limits_raise_instead_of_inventing_tail_mass():
    class InvalidCDF:
        def cdf(self, x):
            return 0.9 * Normal().cdf(x)

    with pytest.raises(ValueError):
        fair_values(InvalidCDF(), brackets())
