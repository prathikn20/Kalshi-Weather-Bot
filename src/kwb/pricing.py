"""Pure integer-high partition pricing without probability normalization."""

from collections.abc import Sequence
from math import fsum, inf, isfinite

from kwb.eval.scoring import PROBABILITY_SUM_TOLERANCE
from kwb.forecast.base import Distribution
from kwb.schemas import Bracket, MarketDetails


def bracket_from_market(market: MarketDetails) -> Bracket:
    lower, upper = market.lower_bound_f, market.upper_bound_f
    if lower is not None and not market.lower_inclusive:
        lower += 1
    if upper is not None and not market.upper_inclusive:
        upper -= 1
    return Bracket(ticker=market.ticker, lower=lower, upper=upper)


def ordered_brackets(brackets: Sequence[Bracket]) -> tuple[Bracket, ...]:
    ordered = tuple(sorted(brackets, key=lambda b: -inf if b.lower is None else b.lower))
    if not ordered or len({b.ticker for b in ordered}) != len(ordered):
        raise ValueError("Brackets must have unique tickers")
    if ordered[0].lower is not None or ordered[-1].upper is not None:
        raise ValueError("Both unbounded tails are required")
    for left, right in zip(ordered[:-1], ordered[1:], strict=True):
        if left.upper is None or right.lower is None or left.upper + 1 != right.lower:
            raise ValueError("Bracket gap, overlap or misplaced tail")
    return ordered


def fair_values(dist: Distribution, brackets: Sequence[Bracket]) -> dict[str, float]:
    ordered = ordered_brackets(brackets)
    left_tail, right_tail = dist.cdf(-inf), dist.cdf(inf)
    if (
        not all(isfinite(p) and 0 <= p <= 1 for p in (left_tail, right_tail))
        or left_tail > PROBABILITY_SUM_TOLERANCE
        or 1 - right_tail > PROBABILITY_SUM_TOLERANCE
    ):
        raise ValueError("CDF limits must reach zero and one")
    probabilities = {}
    for bracket in ordered:
        low = left_tail if bracket.lower is None else dist.cdf(bracket.lower - 1)
        high = right_tail if bracket.upper is None else dist.cdf(bracket.upper)
        if not all(isfinite(p) and 0 <= p <= 1 for p in (low, high)) or low > high:
            raise ValueError("Distribution violates probability bounds or monotonicity")
        probabilities[bracket.ticker] = high - low
    if abs(fsum(probabilities.values()) - 1) > PROBABILITY_SUM_TOLERANCE:
        raise ValueError("Model probabilities do not sum to one")
    return probabilities
