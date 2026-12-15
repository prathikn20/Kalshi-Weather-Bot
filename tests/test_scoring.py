"""Scoring invariants against analytic and hand-computed references."""

from copy import deepcopy
from dataclasses import dataclass
from math import erf, erfc, exp, inf, nan, nextafter, pi, sqrt
from random import Random

import pytest

from kwb.eval.scoring import (
    PROBABILITY_SUM_TOLERANCE,
    brier_score,
    crps,
    reliability,
)


@dataclass(frozen=True)
class Normal:
    mean: float
    spread: float

    def cdf(self, x: float) -> float:
        return 0.5 * erfc(-(x - self.mean) / (self.spread * sqrt(2)))


@dataclass(frozen=True)
class PointMass:
    value: float

    def cdf(self, x: float) -> float:
        return float(x >= self.value)


def normal_closed_form(mean: float, spread: float, observation: float) -> float:
    # Gneiting and Raftery (2007), p. 367, reversing their reward convention.
    z = (observation - mean) / spread
    phi = exp(-z * z / 2) / sqrt(2 * pi)
    return spread * (z * erf(z / sqrt(2)) + 2 * phi - 1 / sqrt(pi))


@pytest.mark.parametrize("mean,spread", [(-20, 0.2), (0, 1), (50, 3), (100, 15)])
@pytest.mark.parametrize("offset", [-20, -1, 0, 0.7, 20])
def test_normal_crps_matches_the_closed_form_inside_and_far_outside_the_distribution(
    mean, spread, offset
):
    observation = mean + offset * spread
    lower = min(mean - 10 * spread, observation - spread)
    upper = max(mean + 10 * spread, observation + spread)
    actual = crps(Normal(mean, spread), observation, lower=lower, upper=upper)
    # At |z| >= 10, Q(z) <= phi(z)/z (Mills bound). Thus each omitted
    # integral of Q(z)^2 is <= spread * phi(10)^2 / (2 * 10^3).
    tail_error_bound = spread * (exp(-50) / sqrt(2 * pi)) ** 2 / 1000
    assert tail_error_bound < 1e-40
    assert abs(actual - normal_closed_form(mean, spread, observation)) <= 1e-3


@pytest.mark.parametrize("value,observation", [(50, 45), (50, 55), (0.123, -2.9), (-1.3, 9.1)])
def test_point_mass_crps_equals_the_absolute_error(value, observation):
    score = crps(
        PointMass(value),
        observation,
        lower=min(value, observation) - 10,
        upper=max(value, observation) + 10,
    )
    assert abs(score - abs(value - observation)) <= 1e-3


@pytest.mark.parametrize("observation", [-7.25, 0, 50])
def test_crps_is_nonnegative_and_a_point_mass_at_the_observation_scores_within_tolerance(
    observation,
):
    tolerance = 1e-4
    for dist in (PointMass(observation), PointMass(observation + 1.3), Normal(observation, 0.2)):
        score = crps(
            dist,
            observation,
            lower=observation - 10,
            upper=observation + 10,
            absolute_tolerance=tolerance,
        )
        assert score >= 0
        if isinstance(dist, PointMass) and dist.value == observation:
            assert score <= tolerance


def test_the_true_normal_forecast_has_lower_mean_crps_than_each_misspecified_forecast():
    rng = Random(20261116)
    observations = [rng.gauss(50, 3) for _ in range(512)]
    forecasts = [Normal(50, 3), Normal(50, 1.5), Normal(50, 6), Normal(52, 3)]
    means = [
        sum(crps(dist, y, lower=0, upper=100) for y in observations) / len(observations)
        for dist in forecasts
    ]
    assert all(means[0] < other for other in means[1:]), means


@pytest.mark.parametrize("kind", ["decreasing", "negative", "too_large", "nan", "inf", "tails"])
def test_crps_rejects_invalid_cdfs_without_clipping_or_coercion(kind):
    class Invalid:
        def cdf(self, x):
            if kind == "decreasing":
                return 0 if x < -1 else 0.7 if x < 0 else 0.3 if x < 1 else 1
            if kind == "negative":
                return -0.1 if x < 0 else 1
            if kind == "too_large":
                return 0 if x < 0 else 1.1
            return {"nan": nan, "inf": inf, "tails": 0.5}[kind]

    with pytest.raises(ValueError):
        crps(Invalid(), 0, lower=-2, upper=2)


def test_brier_is_the_mean_squared_bracket_error_and_rejects_invalid_inputs():
    assert brier_score({"a": 0.2, "b": 0.5, "c": 0.3}, "b") == pytest.approx(0.38 / 3)
    for probabilities, settled in [({"a": 0.4, "b": 0.4}, "a"), ({"a": 1}, "missing"), ({}, "a")]:
        with pytest.raises(ValueError):
            brier_score(probabilities, settled)


def test_brier_validates_probability_ranges_and_uses_only_absolute_sum_tolerance():
    for invalid in [-0.1, 1.1, nan, inf]:
        with pytest.raises(ValueError):
            brier_score({"a": invalid, "b": 1 - invalid}, "a")
    tolerance = PROBABILITY_SUM_TOLERANCE
    assert brier_score({"a": 0.5, "b": 0.5 + tolerance / 2}, "a") >= 0
    with pytest.raises(ValueError):
        brier_score({"a": 0.5, "b": 0.5 + 2 * tolerance}, "a")


def test_reliability_reports_observed_frequency_and_retains_empty_bins():
    predictions = [(0.70, 1)] * 110 + [(0.70, 0)] * 90
    bins = reliability(predictions, bin_edges=[0, 0.5, 0.8, 1])
    assert len(bins) == 3
    assert bins[1].count == 200
    assert bins[1].mean_probability == pytest.approx(0.70)
    assert bins[1].observed_frequency == 0.55
    for empty in (bins[0], bins[2]):
        assert empty.count == 0
        assert empty.mean_probability is None
        assert empty.observed_frequency is None


def test_scoring_functions_repeat_results_without_mutating_inputs():
    dist = Normal(50, 3)
    probabilities = {"a": 0.25, "b": 0.75}
    predictions = [(0.1, 0), (0.9, 1)]
    edges = [0, 0.5, 1]
    original = deepcopy((dist, probabilities, predictions, edges))

    def scores():
        return (
            crps(dist, 51, lower=0, upper=100),
            brier_score(probabilities, "a"),
            reliability(predictions, bin_edges=edges),
        )

    assert scores() == scores()
    assert (dist, probabilities, predictions, edges) == original


def test_reliability_assigns_edges_to_the_right_bin_and_includes_one():
    bins = reliability([(0, 0), (0.5, 1), (1, 1)], bin_edges=[0, 0.5, 1])
    assert [b.count for b in bins] == [1, 2]
    assert bins[1].mean_probability == 0.75
    assert all(b.count == 0 for b in reliability([], bin_edges=[0, 0.5, 1]))


@pytest.mark.parametrize(
    "edges", [[], [0], [0, 0.5], [0.1, 1], [0, 0.5, 0.5, 1], [0, 1, 0.5, 1], [0, nan, 1]]
)
def test_reliability_rejects_invalid_bin_edges(edges):
    with pytest.raises(ValueError):
        reliability([], bin_edges=edges)


@pytest.mark.parametrize(
    "pair", [(-0.1, 0), (1.1, 1), (nan, 0), (inf, 0), (0.5, 2), (0.5, 0.5), (0.5, True)]
)
def test_reliability_rejects_invalid_predictions_and_outcomes(pair):
    with pytest.raises(ValueError):
        reliability([pair], bin_edges=[0, 1])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lower": 0},
        {"lower": nan},
        {"upper": inf},
        {"lower": 3},
        {"absolute_tolerance": 0},
        {"absolute_tolerance": nan},
        {"tail_probability_tolerance": -0.1},
        {"tail_probability_tolerance": 0.5},
        {"max_evaluations": 2},
        {"max_evaluations": 3.5},
    ],
)
def test_crps_rejects_invalid_integration_configuration(kwargs):
    arguments = {"lower": -2, "upper": 2} | kwargs
    with pytest.raises(ValueError):
        crps(PointMass(0), 0, **arguments)


def test_crps_raises_when_the_evaluation_budget_is_exhausted():
    with pytest.raises(RuntimeError, match="budget"):
        crps(Normal(0, 1), 0, lower=-10, upper=10, max_evaluations=3)


def test_crps_raises_when_floating_point_resolution_is_exhausted():
    with pytest.raises(RuntimeError, match="resolution"):
        crps(PointMass(1), 1, lower=nextafter(1, -inf), upper=nextafter(1, inf))
