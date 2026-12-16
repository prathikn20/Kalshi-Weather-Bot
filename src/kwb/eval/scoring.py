"""Pure, lower-is-better probability scores and fixed-bin reliability summaries."""

from collections.abc import Sequence
from dataclasses import dataclass
from heapq import heappop, heappush
from math import fsum, isfinite

from kwb.forecast.base import Distribution

PROBABILITY_SUM_TOLERANCE = 1e-9


def _probability(value: float) -> None:
    if not isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Probability must be finite and in [0, 1]")


def crps(
    dist: Distribution,
    observation: float,
    *,
    lower: float,
    upper: float,
    absolute_tolerance: float = 1e-3,
    tail_probability_tolerance: float = 1e-8,
    max_evaluations: int = 100_000,
) -> float:
    """Approximate CRPS in degrees Fahrenheit, using only CDF evaluations.

    Integrate F(x)^2 below the observation and (1-F(x))^2 above it.
    Monotone endpoint rectangles enclose each integral, including at jumps.
    Refine the interval with the widest enclosure until the total enclosure
    width is at most twice absolute_tolerance, then return its midpoint.
    The finite-interval error is at most absolute_tolerance, apart from rounding.

    Bounds must strictly contain the observation. Endpoint probabilities must
    be within tail_probability_tolerance of 0 and 1. This check does NOT bound
    omitted tail integrals: total error also includes unknown truncation error.
    Callers must choose adequate bounds for their distribution. Integer-valued
    observations require no rounding or change to the continuous integral.

    Validation covers sampled CDF values, not unsampled behavior or continuity.
    A 16-interval seed grid on each side precedes adaptive bisection. Invalid
    inputs/CDF values raise ValueError; exhausted evaluation or floating-point
    resolution raises RuntimeError. No values are clipped or normalized.

    Reference: Gneiting and Raftery (2007), section 4.2, with their reward sign
    reversed: https://sites.stat.washington.edu/raftery/Research/PDF/Gneiting2007jasa.pdf
    """
    if not all(isfinite(x) for x in (lower, observation, upper)):
        raise ValueError("Bounds and observation must be finite")
    if not lower < observation < upper or not isfinite(upper - lower):
        raise ValueError("Finite bounds must strictly contain the observation")
    if not isfinite(absolute_tolerance) or absolute_tolerance <= 0:
        raise ValueError("absolute_tolerance must be finite and positive")
    if not isfinite(tail_probability_tolerance) or not 0 <= tail_probability_tolerance < 0.5:
        raise ValueError("tail_probability_tolerance must be finite and in [0, 0.5)")
    if type(max_evaluations) is not int or max_evaluations < 3:
        raise ValueError("max_evaluations must be an integer of at least 3")

    evaluations = 0

    def evaluate(x: float) -> float:
        nonlocal evaluations
        if evaluations >= max_evaluations:
            raise RuntimeError("CRPS evaluation budget exhausted")
        evaluations += 1
        probability = dist.cdf(x)
        _probability(probability)
        return probability

    first, middle, last = (evaluate(x) for x in (lower, observation, upper))
    if not first <= middle <= last:
        raise ValueError("CDF must be nondecreasing")
    if first > tail_probability_tolerance or 1 - last > tail_probability_tolerance:
        raise ValueError("CDF does not reach approximately 0 and 1 within the bounds")

    # Each heap entry holds (-enclosure width, left, right, F(left), F(right), side).
    heap: list[tuple[float, float, float, float, float, bool]] = []

    def areas(a: float, b: float, fa: float, fb: float, below: bool) -> tuple[float, float]:
        low, high = (fa * fa, fb * fb) if below else ((1 - fb) ** 2, (1 - fa) ** 2)
        return (b - a) * low, (b - a) * high

    def push(a: float, b: float, fa: float, fb: float, below: bool) -> float:
        low_area, high_area = areas(a, b, fa, fb, below)
        gap = high_area - low_area
        heappush(heap, (-gap, a, b, fa, fb, below))
        return gap

    for a, b, fa, fb, below in (
        (lower, observation, first, middle, True),
        (observation, upper, middle, last, False),
    ):
        previous_x, previous_f = a, fa
        for index in range(1, 17):
            x = b if index == 16 else a + (b - a) * (index / 16)
            if not previous_x < x <= b:
                raise RuntimeError("CRPS seed grid exhausted floating-point resolution")
            fx = fb if index == 16 else evaluate(x)
            if not previous_f <= fx <= fb:
                raise ValueError("CDF must be nondecreasing")
            push(previous_x, x, previous_f, fx, below)
            previous_x, previous_f = x, fx

    gap = fsum(-item[0] for item in heap)
    while True:
        if gap <= 2 * absolute_tolerance:
            # Recompute before accepting to avoid drift in incremental gap updates.
            gap = fsum(-item[0] for item in heap)
            if gap <= 2 * absolute_tolerance:
                return fsum(
                    fsum(area / 2 for area in areas(a, b, fa, fb, side))
                    for _, a, b, fa, fb, side in heap
                )
        negative_gap, a, b, fa, fb, below = heappop(heap)
        x = a + (b - a) / 2
        if not a < x < b:
            raise RuntimeError("CRPS refinement exhausted floating-point resolution")
        fx = evaluate(x)
        if not fa <= fx <= fb:
            raise ValueError("CDF must be nondecreasing")
        left_gap = push(a, x, fa, fx, below)
        right_gap = push(x, b, fx, fb, below)
        gap = fsum((gap, negative_gap, left_gap, right_gap))


def brier_score(probabilities: dict[str, float], settled_key: str) -> float:
    """Return the mean squared probability error over brackets.

    This is the categorical quadratic score divided by the number of brackets,
    so it is comparable only to scores computed by this same function.
    The settled bracket has outcome 1; every other bracket has outcome 0.
    Probabilities must sum to 1 within PROBABILITY_SUM_TOLERANCE (absolute only).
    Future pricing must reuse this tolerance; probabilities are never normalized.

    Reference: Gneiting and Raftery (2007), Example 1 (reverse reward sign and
    divide by bracket count):
    https://sites.stat.washington.edu/raftery/Research/PDF/Gneiting2007jasa.pdf
    """
    if not probabilities or settled_key not in probabilities:
        raise ValueError("The settled bracket must be present in a nonempty mapping")
    for probability in probabilities.values():
        _probability(probability)
    if abs(fsum(probabilities.values()) - 1) > PROBABILITY_SUM_TOLERANCE:
        raise ValueError("Bracket probabilities must sum to 1")
    return fsum((p - (key == settled_key)) ** 2 for key, p in probabilities.items()) / len(
        probabilities
    )


@dataclass(frozen=True)
class ReliabilityBin:
    """A fixed probability bin; empty-bin averages are undefined (None)."""

    lower: float
    upper: float
    count: int
    mean_probability: float | None
    observed_frequency: float | None


def reliability(
    predictions: Sequence[tuple[float, int]],
    *,
    bin_edges: Sequence[float],
) -> tuple[ReliabilityBin, ...]:
    """Summarize calibration in explicit fixed bins spanning [0, 1].

    Bins include their left edge and exclude their right edge, except the final
    bin includes 1. Every bin is returned, including empty bins. Outcomes must
    be integers 0 or 1; invalid values raise rather than being coerced.
    """
    edges = tuple(bin_edges)
    if len(edges) < 2:
        raise ValueError("At least two bin edges are required")
    for edge in edges:
        _probability(edge)
    if (
        edges[0] != 0
        or edges[-1] != 1
        or any(a >= b for a, b in zip(edges[:-1], edges[1:], strict=True))
    ):
        raise ValueError("Bin edges must strictly increase from 0 to 1")
    bins: list[list[tuple[float, int]]] = [[] for _ in edges[1:]]
    for probability, outcome in predictions:
        _probability(probability)
        if type(outcome) is not int or outcome not in (0, 1):
            raise ValueError("Outcome must be an integer 0 or 1")
        for index, right in enumerate(edges[1:]):
            if probability < right or index == len(bins) - 1:
                bins[index].append((probability, outcome))
                break
    return tuple(
        ReliabilityBin(
            lower=left,
            upper=right,
            count=len(samples),
            mean_probability=fsum(p for p, _ in samples) / len(samples) if samples else None,
            observed_frequency=fsum(o for _, o in samples) / len(samples) if samples else None,
        )
        for left, right, samples in zip(edges[:-1], edges[1:], bins, strict=True)
    )


def ranked_probability_score(
    probabilities: dict[str, float], settled_key: str, *, ordered_tickers: Sequence[str]
) -> float:
    """Mean squared cumulative error over the K-1 ordered bracket thresholds."""
    # Reuse the same strict probability validation and sum tolerance as Brier.
    brier_score(probabilities, settled_key)
    if len(ordered_tickers) < 2 or len(set(ordered_tickers)) != len(ordered_tickers):
        raise ValueError("RPS requires at least two unique ordered brackets")
    if set(ordered_tickers) != set(probabilities):
        raise ValueError("RPS ordering must contain every bracket exactly once")
    observed = ordered_tickers.index(settled_key)
    cumulative = 0.0
    errors = []
    for index, ticker in enumerate(ordered_tickers[:-1]):
        cumulative = fsum((cumulative, probabilities[ticker]))
        errors.append((cumulative - (observed <= index)) ** 2)
    return fsum(errors) / (len(ordered_tickers) - 1)
