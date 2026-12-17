"""Torch-free integer-high mixtures, including mixtures of seed predictions."""

from dataclasses import asdict, dataclass
from math import ceil, erfc, exp, floor, fsum, inf, isfinite, pi, sqrt


@dataclass(frozen=True)
class IntegerNormalMixture:
    weights: tuple[float, ...]
    means: tuple[float, ...]
    scales: tuple[float, ...]
    raw_forecast: float
    training_count: int

    def __post_init__(self):
        if (
            not self.weights
            or len(self.weights) != len(self.means)
            or len(self.weights) != len(self.scales)
            or any(
                not isfinite(v)
                for v in (*self.weights, *self.means, *self.scales, self.raw_forecast)
            )
            or any(w < 0 for w in self.weights)
            or fsum(self.weights) != 1
            or any(s <= 0 for s in self.scales)
            or self.training_count < 1
        ):
            raise ValueError("Invalid neural mixture")

    @property
    def mean(self):
        return fsum(w * m for w, m in zip(self.weights, self.means, strict=True))

    @property
    def standard_deviation(self):
        return sqrt(
            fsum(
                w * (s * s + (m - self.mean) ** 2)
                for w, m, s in zip(self.weights, self.means, self.scales, strict=True)
            )
        )

    def cdf(self, x: float) -> float:
        if x == -inf:
            return 0.0
        if x == inf:
            return 1.0
        if not isfinite(x):
            raise ValueError("CDF argument must not be NaN")
        threshold = floor(x) + 0.5
        return fsum(
            w * erfc((m - threshold) / (s * sqrt(2))) / 2
            for w, m, s in zip(self.weights, self.means, self.scales, strict=True)
        )

    def bounds(self, observation):
        tail = fsum(
            w * 2 * (s * exp(-50) / sqrt(2 * pi) + 0.25 * erfc(10 / sqrt(2)))
            for w, s in zip(self.weights, self.scales, strict=True)
        )
        return (
            floor(
                min(
                    observation, *(m - 10 * s for m, s in zip(self.means, self.scales, strict=True))
                )
                - 2
            ),
            ceil(
                max(
                    observation, *(m + 10 * s for m, s in zip(self.means, self.scales, strict=True))
                )
                + 2
            ),
            tail,
        )

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, values):
        return cls(**{**values, **{k: tuple(values[k]) for k in ("weights", "means", "scales")}})
