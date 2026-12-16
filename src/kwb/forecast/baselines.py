"""Point-in-time NDFD error-distribution baseline on integer daily highs."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from math import ceil, erfc, exp, floor, fsum, inf, isfinite, pi, sqrt
from statistics import mean, pvariance, stdev

from kwb.forecast.base import Distribution
from kwb.store import aware_utc


class NoPrediction(ValueError):
    """A prediction or historical error is unavailable for an explicit reason."""


def decision_time(day: date) -> datetime:
    return datetime.combine(day - timedelta(days=1), datetime.min.time(), UTC) + timedelta(hours=18)


@dataclass(frozen=True)
class Baseline1Config:
    family: str
    window: str
    days: int

    def __post_init__(self):
        if self.family not in {"normal", "empirical"}:
            raise ValueError("Unknown error family")
        allowed = {"trailing": {45, 90, 180, 365}, "seasonal": {30, 45, 60}}
        if (
            self.window not in allowed
            or type(self.days) is not int
            or self.days not in allowed[self.window]
        ):
            raise ValueError("Unknown error window")

    @property
    def name(self):
        return f"{self.window}-{self.days}-{self.family}"

    def contains(self, historical: date, target: date) -> bool:
        if historical >= target:
            return False
        if self.window == "trailing":
            return historical >= target - timedelta(days=self.days)
        # Shared leap-year month/day positions align dates across years.
        a = date(2000, historical.month, historical.day).timetuple().tm_yday
        b = date(2000, target.month, target.day).timetuple().tm_yday
        distance = abs(a - b)
        return min(distance, 366 - distance) <= self.days


CANDIDATES = tuple(
    Baseline1Config(family, window, days)
    for window, widths in (("trailing", (45, 90, 180, 365)), ("seasonal", (30, 45, 60)))
    for days in widths
    for family in ("normal", "empirical")
)


@dataclass(frozen=True)
class ErrorRecord:
    day: date
    error: int
    forecast_key: str
    label_product: str


@dataclass(frozen=True)
class FittedHigh:
    """Gaussian or Gaussian mixture rounded to integer Fahrenheit via the CDF."""

    raw_forecast: int
    components: tuple[tuple[float, int], ...]
    scale: float
    mean: float
    standard_deviation: float
    training_count: int
    _cdf_cache: dict = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        if not self.components or any(
            not isfinite(m) or type(n) is not int or n <= 0 for m, n in self.components
        ):
            raise ValueError("Invalid distribution components")
        if (
            not all(isfinite(v) for v in (self.scale, self.mean, self.standard_deviation))
            or self.scale < 0
            or self.standard_deviation < 0
        ):
            raise ValueError("Invalid fitted moments")
        if self.training_count < 30:
            raise ValueError("At least 30 errors are required")

    def cdf(self, x: float) -> float:
        if x == -inf:
            return 0.0
        if x == inf:
            return 1.0
        if not isfinite(x):
            raise ValueError("CDF argument must not be NaN")
        k = floor(x)
        if k not in self._cdf_cache:
            threshold = k + 0.5
            if self.scale == 0:
                probability = fsum(n for m, n in self.components if m <= threshold) / sum(
                    n for _, n in self.components
                )
            else:
                probability = fsum(
                    n * erfc((m - threshold) / (self.scale * sqrt(2))) / 2
                    for m, n in self.components
                ) / sum(n for _, n in self.components)
            self._cdf_cache[k] = probability
        return self._cdf_cache[k]

    def bounds(self, observation):
        low = floor(min(observation, *(m for m, _ in self.components)) - 10 * self.scale - 2)
        high = ceil(max(observation, *(m for m, _ in self.components)) + 10 * self.scale + 2)
        # With >=10 kernel SD beyond every component, bound each omitted integral
        # by its first tail moment. Integer rounding adds <=0.5 to that moment.
        tail_bound = 2 * (self.scale * exp(-50) / sqrt(2 * pi) + 0.5 * erfc(10 / sqrt(2)) / 2)
        return low, high, tail_bound

    def to_dict(self):
        return {k: v for k, v in asdict(self).items() if k != "_cdf_cache"}

    @classmethod
    def from_dict(cls, values):
        values = dict(values)
        values["components"] = tuple((float(m), n) for m, n in values["components"])
        return cls(**values)


def fit(raw, records, target, config):
    errors = [r.error for r in records if config.contains(r.day, target)]
    if len(errors) < 30:
        raise NoPrediction("fewer than 30 usable errors")
    bias = mean(errors)
    spread = stdev(errors)
    if config.family == "normal":
        components, scale, variance = ((raw + bias, 1),), spread, spread**2
    else:
        scale = spread * (4 / (3 * len(errors))) ** 0.2
        components = tuple((raw + error, count) for error, count in sorted(Counter(errors).items()))
        variance = pvariance(errors) + scale**2
    return FittedHigh(raw, components, scale, raw + bias, sqrt(variance), len(errors))


def latest_forecast(rows, as_of):
    eligible = [r for r in rows if r.available_at <= as_of]
    if not eligible:
        raise NoPrediction("no visible forecast")
    latest = max(r.filename_time for r in eligible)
    chosen = [r for r in eligible if r.filename_time == latest]
    if len(chosen) != 1:
        raise ValueError("Ambiguous latest forecast")
    row = chosen[0]
    if as_of - row.available_at > timedelta(hours=12):
        raise NoPrediction("forecast older than 12 hours")
    return row


class Baseline1:
    def __init__(self, forecast_store, climate_store, config):
        self.forecast_store, self.climate_store, self.config = forecast_store, climate_store, config
        self.last_training_ledger = []

    def prepare(self, station: str, target_date: date, as_of: datetime):
        as_of = aware_utc(as_of)
        if as_of != decision_time(target_date):
            raise ValueError("Only D-1 18:00 UTC is backfilled")
        grouped = defaultdict(list)
        for row in self.forecast_store.get_forecasts(station, as_of):
            grouped[row.target_date].append(row)
        current = latest_forecast(grouped[target_date], as_of)
        records, ledger = [], []
        for label in self.climate_store.get_climate_highs(station, as_of):
            if label.target_date >= target_date:
                continue
            if label.label is None:
                ledger.append(
                    {"day": str(label.target_date), "reason": "nonfinal or missing climate high"}
                )
                continue
            try:
                forecast = latest_forecast(
                    grouped[label.target_date], decision_time(label.target_date)
                )
            except NoPrediction as error:
                ledger.append({"day": str(label.target_date), "reason": str(error)})
                continue
            records.append(
                ErrorRecord(
                    label.target_date,
                    label.label - forecast.native_fahrenheit,
                    forecast.key,
                    label.product_id,
                )
            )
        self.last_training_ledger = ledger
        return current.native_fahrenheit, records

    def predict(self, station: str, target_date: date, as_of: datetime) -> Distribution:
        raw, records = self.prepare(station, target_date, as_of)
        return fit(raw, records, target_date, self.config)
