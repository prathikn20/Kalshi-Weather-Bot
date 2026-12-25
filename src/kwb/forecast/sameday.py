"""Same-day forecast: the larger of the high so far and the forecast for the hours left.

final high = max(H + bump, M), where H is the highest original METAR of the climate day
so far and M is Gaussian around NBM's highest remaining hourly temperature plus a bias.
Parameters are fitted once, on dates before the first prediction, and then never change.
"""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from math import erfc, floor, inf, isfinite, sqrt

import numpy as np

from kwb.forecast.baselines import NoPrediction
from kwb.stations import climate_bounds
from kwb.store import aware_utc

DECISION_HOURS = (9, 12, 15)
BASE_DELAY = timedelta(minutes=30)  # Already inside every Observation.available_at.
STALE_AFTER = timedelta(minutes=90)
OLDEST_CYCLE = timedelta(hours=4)
MINIMUM_CASES = 180
MINIMUM_SCALE = 0.1
BUMPS = tuple(k / 10 for k in range(21))  # Fahrenheit
CANDIDATES = ("C1", "C2", "C3", "C4", "C5")


def sameday_decision_time(station: str, day: date, hour: int) -> datetime:
    """Hours after climate-day start, so local standard time in summer as well."""
    return climate_bounds(station, day)[0] + timedelta(hours=hour)


@dataclass(frozen=True)
class Features:
    """Everything a prediction uses. All of it was visible at the decision time."""

    station: str
    day: date
    hour: int
    high_so_far: float
    remaining_high: int
    remaining_spread: float
    last_observed_at: datetime
    cycle_at: datetime


def features(
    observations,
    nbh,
    station: str,
    day: date,
    as_of: datetime,
    *,
    delay: timedelta = BASE_DELAY,
) -> Features:
    """Read both feeds as of the decision, or raise NoPrediction. Gaps are never filled."""
    as_of = aware_utc(as_of)
    hours = {sameday_decision_time(station, day, h): h for h in DECISION_HOURS}
    if as_of not in hours:
        raise ValueError("Same-day predictions exist only at 09:00, 12:00 and 15:00 standard time")
    if delay < BASE_DELAY:
        raise ValueError("The observation delay cannot be shorter than the stored one")
    start, end = climate_bounds(station, day)
    # A longer assumed delay is the same feed read with an earlier clock.
    feed_clock = as_of - (delay - BASE_DELAY)
    today = []
    for row in reversed(observations.get_observations(station, feed_clock)):
        if row.valid_at < start:
            break
        if row.temperature_tenths_c is not None:
            today.append(row)
    if not today or feed_clock - today[0].valid_at > STALE_AFTER:
        raise NoPrediction("no recent observation")
    last = today[0].valid_at
    card = nbh.latest_nbh(station, as_of)
    if card is None or as_of - card.cycle_at > OLDEST_CYCLE:
        raise NoPrediction("no recent hourly forecast")
    # Hours between the last report and the decision count as remaining: nobody has
    # seen them yet, and leaving them out would hide a peak that falls in the gap.
    left = [(t, s) for valid, t, s in card.hours() if last < valid < end]
    if card.hours()[-1][0] < end - timedelta(hours=1):
        raise NoPrediction("hourly forecast ends before the climate day")
    return Features(
        station=station,
        day=day,
        hour=hours[as_of],
        high_so_far=max(r.temperature_tenths_c for r in today) * 0.18 + 32,
        remaining_high=max(t for t, _ in left),
        remaining_spread=sum(s for _, s in left) / len(left),
        last_observed_at=last,
        cycle_at=card.cycle_at,
    )


def observed_floor(high_so_far: float) -> int:
    """Lowest final high the settlement report can plausibly show: rounded H minus 1."""
    return floor(high_so_far + 0.5) - 1


@dataclass(frozen=True)
class SamedayHigh:
    """Distribution of max(reached, Gaussian) on integer Fahrenheit highs."""

    reached: float
    center: float
    scale: float

    def __post_init__(self):
        if not all(isfinite(v) for v in (self.reached, self.center, self.scale)):
            raise ValueError("Same-day distribution parameters must be finite")
        if self.scale < MINIMUM_SCALE:
            raise ValueError("Same-day error spread is below its minimum")

    def cdf(self, x: float) -> float:
        if x == -inf:
            return 0.0
        if x == inf:
            return 1.0
        if not isfinite(x):
            raise ValueError("CDF argument must not be NaN")
        threshold = floor(x) + 0.5
        if threshold < self.reached:
            return 0.0
        return erfc((self.center - threshold) / (self.scale * sqrt(2))) / 2

    def bounds(self, observation: float) -> tuple[int, int]:
        """Integration limits for CRPS, ten spreads beyond the center."""
        low = min(observation, self.reached, self.center - 10 * self.scale)
        high = max(observation, self.reached, self.center + 10 * self.scale)
        return floor(low) - 2, floor(high) + 3

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Parameters:
    """One station's fitted numbers. Bias is by month, spread intercept by decision hour."""

    bias: tuple[float, ...]
    scale_base: tuple[float, ...]
    scale_slope: float
    bump: float

    def __post_init__(self):
        values = (*self.bias, *self.scale_base, self.scale_slope, self.bump)
        if len(self.bias) != 12 or len(self.scale_base) != len(DECISION_HOURS):
            raise ValueError("Expected 12 monthly biases and one spread per decision hour")
        if not all(isfinite(v) for v in values):
            raise ValueError("Fitted parameters must be finite")
        if min(self.scale_base) < MINIMUM_SCALE or self.scale_slope < 0 or self.bump < 0:
            raise ValueError("Fitted spread or bump is out of range")

    def distribution(self, row: Features) -> SamedayHigh:
        return SamedayHigh(
            reached=row.high_so_far + self.bump,
            center=row.remaining_high + self.bias[row.day.month - 1],
            scale=self.scale_base[DECISION_HOURS.index(row.hour)]
            + self.scale_slope * row.remaining_spread,
        )

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, values: dict) -> "Parameters":
        return cls(
            tuple(values["bias"]),
            tuple(values["scale_base"]),
            values["scale_slope"],
            values["bump"],
        )


def integer_crps(reached, center, scale, labels):
    """Exact CRPS per case. Both CDFs step only at integers, so the integral is a sum."""
    from scipy.special import ndtr  # Predictions must work where scipy is absent.

    low = floor(min(reached.min(), labels.min(), (center - 8 * scale).min())) - 1
    high = floor(max(reached.max(), labels.max(), (center + 8 * scale).max())) + 2
    k = np.arange(low, high + 1)
    threshold = k[None, :] + 0.5
    cdf = ndtr((threshold - center[:, None]) / scale[:, None])
    cdf[threshold < reached[:, None]] = 0.0
    return ((cdf - (k[None, :] >= labels[:, None])) ** 2).sum(axis=1)


def fit(candidate: str, cases: Sequence[tuple[Features, int]]) -> Parameters:
    """Minimise mean CRPS for one station. Each candidate frees a different set of numbers."""
    from scipy.optimize import minimize

    if candidate not in CANDIDATES:
        raise ValueError(f"Unknown same-day candidate {candidate!r}")
    if len({row.station for row, _ in cases}) != 1 or len(cases) < MINIMUM_CASES:
        raise ValueError(f"Expected one station and at least {MINIMUM_CASES} training cases")
    reached = np.array([row.high_so_far for row, _ in cases])
    remaining = np.array([float(row.remaining_high) for row, _ in cases])
    spread = np.array([row.remaining_spread for row, _ in cases])
    labels = np.array([label for _, label in cases])
    # Column of the free bias and of the free spread intercept that each case uses.
    month = np.array([row.day.month - 1 if candidate == "C4" else 0 for row, _ in cases])
    hour = np.array(
        [DECISION_HOURS.index(row.hour) if candidate == "C3" else 0 for row, _ in cases]
    )
    biases = 12 if candidate == "C4" else 1
    bases = len(DECISION_HOURS) if candidate == "C3" else 1
    if len(set(month)) != biases or len(set(hour)) != bases:
        raise ValueError("Training cases do not cover every month or decision hour being fitted")
    sloped = candidate in {"C2", "C4", "C5"}

    def loss(values, bump):
        scale = values[biases + hour] + (values[-1] * spread if sloped else 0.0)
        return integer_crps(reached + bump, remaining + values[month], scale, labels).mean()

    start = np.array([0.0] * biases + [1.5] * bases + [0.5] * sloped)
    limits = [(-15, 15)] * biases + [(MINIMUM_SCALE, 15)] * bases + [(0, 10)] * sloped
    best = None
    # CRPS jumps as the bump crosses a rounding boundary, so it is searched on a grid.
    for bump in BUMPS if candidate == "C5" else (0.0,):
        found = minimize(loss, start, args=(bump,), method="L-BFGS-B", bounds=limits)
        if not found.success:
            raise ValueError(f"{candidate} fit failed: {found.message}")
        if best is None or found.fun < best[0]:
            best = float(found.fun), bump, found.x
        start = found.x
    _, bump, values = best
    bias, base = values[:biases].tolist(), values[biases : biases + bases].tolist()
    return Parameters(
        bias=tuple(bias if biases == 12 else bias * 12),
        scale_base=tuple(base if bases > 1 else base * len(DECISION_HOURS)),
        scale_slope=float(values[-1]) if sloped else 0.0,
        bump=bump,
    )


class SamedayForecaster:
    """Forecaster over pinned station readers and parameters fitted before any prediction."""

    def __init__(
        self,
        observations: Mapping[str, object],
        nbh: Mapping[str, object],
        parameters: Mapping[str, Parameters],
        *,
        fitted_as_of: datetime,
        delay: timedelta = BASE_DELAY,
    ):
        self.observations, self.nbh, self.parameters = observations, nbh, parameters
        self.fitted_as_of, self.delay = aware_utc(fitted_as_of), delay

    def read(self, station: str, target_date: date, as_of: datetime) -> Features:
        """The inputs `predict` uses, for reports that need the high so far."""
        if aware_utc(as_of) < self.fitted_as_of:
            raise ValueError("Parameters were fitted with labels newer than this decision")
        return features(
            self.observations[station],
            self.nbh[station],
            station,
            target_date,
            as_of,
            delay=self.delay,
        )

    def predict(self, station: str, target_date: date, as_of: datetime) -> SamedayHigh:
        return self.parameters[station].distribution(self.read(station, target_date, as_of))
