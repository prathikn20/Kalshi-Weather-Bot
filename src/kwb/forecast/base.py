"""Forecaster and Distribution protocols."""

from datetime import date, datetime
from typing import Protocol


class Distribution(Protocol):
    """Predictive cumulative distribution function."""

    def cdf(self, x: float) -> float:
        """Return P(daily high <= x), with x in degrees Fahrenheit.

        The CDF is nondecreasing, right-continuous, and returns values in [0, 1].
        """
        ...


class Forecaster(Protocol):
    """Point-in-time probabilistic temperature forecaster."""

    def predict(
        self,
        station: str,
        target_date: date,
        as_of: datetime,
    ) -> Distribution: ...
