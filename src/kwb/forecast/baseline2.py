"""Thirteen fixed point-in-time NBM baselines; numerical libraries load only to fit."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from math import ceil, erfc, exp, floor, inf, isfinite, log, pi, sqrt
from statistics import fmean, stdev

from kwb.forecast.base import Distribution
from kwb.forecast.baselines import NoPrediction, decision_time, latest_forecast
from kwb.store import aware_utc


@dataclass(frozen=True)
class Baseline2Config:
    family: str
    inputs: tuple[str, ...]
    days: int | None

    def __post_init__(self):
        if (
            type(self.family) is not str
            or type(self.inputs) is not tuple
            or any(type(name) is not str for name in self.inputs)
            or self.days is not None
            and type(self.days) is not int
        ):
            raise ValueError("Invalid candidate field types")
        allowed = (
            (
                self.family == "error"
                and self.inputs in (("p50",), ("txn",), ("overnight_max",))
                and self.days in (90, 365)
            )
            or (self.family == "raw" and self.inputs == ("txnmn",) and self.days is None)
            or (
                self.family == "emos"
                and self.inputs
                in (("txnmn",), ("ndfd", "txnmn", "txn"), ("ndfd", "txnmn", "txn", "excess"))
                and self.days in (365, None)
            )
        )
        if not allowed:
            raise ValueError("Unknown Baseline 2 candidate")

    @property
    def name(self):
        return f"{self.family}-{'-'.join(self.inputs)}-{self.days or 'all'}"

    def contains(self, day, target):
        return day < target and (self.days is None or day >= target - timedelta(days=self.days))

    def to_dict(self):
        return {**asdict(self), "inputs": list(self.inputs)}

    @classmethod
    def from_dict(cls, value):
        if set(value) != {"family", "inputs", "days"} or type(value["inputs"]) is not list:
            raise ValueError("Invalid candidate configuration fields")
        return cls(value["family"], tuple(value["inputs"]), value["days"])


CANDIDATES = (
    tuple(
        Baseline2Config("error", (center,), width)
        for center in ("p50", "txn", "overnight_max")
        for width in (90, 365)
    )
    + (Baseline2Config("raw", ("txnmn",), None),)
    + tuple(
        Baseline2Config("emos", features, width)
        for features in (("txnmn",), ("ndfd", "txnmn", "txn"), ("ndfd", "txnmn", "txn", "excess"))
        for width in (365, None)
    )
)


@dataclass(frozen=True)
class IntegerNormalHigh:
    mean: float
    standard_deviation: float
    raw_forecast: float
    training_count: int
    fit_parameters: tuple[float, ...] = ()
    initial_objective: float | None = None
    fitted_objective: float | None = None
    all_zero_excess: bool = False

    def __post_init__(self):
        if (
            not all(isfinite(v) for v in (self.mean, self.standard_deviation, self.raw_forecast))
            or self.standard_deviation < 0
            or self.training_count < 0
        ):
            raise ValueError("Invalid integer-normal moments")

    def cdf(self, x: float) -> float:
        if x == -inf:
            return 0.0
        if x == inf:
            return 1.0
        if not isfinite(x):
            raise ValueError("CDF argument must not be NaN")
        threshold = floor(x) + 0.5
        if self.standard_deviation == 0:
            return float(self.mean <= threshold)
        return erfc((self.mean - threshold) / (self.standard_deviation * sqrt(2))) / 2

    def bounds(self, observation):
        spread = self.standard_deviation
        tail = 2 * (spread * exp(-50) / sqrt(2 * pi) + 0.5 * erfc(10 / sqrt(2)) / 2)
        return (
            floor(min(observation, self.mean) - 10 * spread - 2),
            ceil(max(observation, self.mean) + 10 * spread + 2),
            tail,
        )

    def to_dict(self):
        return {**asdict(self), "fit_parameters": list(self.fit_parameters)}

    @classmethod
    def from_dict(cls, values):
        return cls(**{**values, "fit_parameters": tuple(values["fit_parameters"])})


def gaussian_crps(mean, sd, observation):
    """Continuous normal CRPS used only in EMOS training, Gneiting et al. (2005)."""
    if not all(isfinite(v) for v in (mean, sd, observation)) or sd <= 0:
        raise ValueError("Gaussian CRPS requires finite values and positive spread")
    z = (observation - mean) / sd
    phi = exp(-z * z / 2) / sqrt(2 * pi)
    cdf = erfc(-z / sqrt(2)) / 2
    return sd * (z * (2 * cdf - 1) + 2 * phi - 1 / sqrt(pi))


def fit_emos(training_rows, feature_names):
    import numpy as np
    from scipy.linalg import lstsq
    from scipy.optimize import minimize
    from scipy.special import ndtr

    rows = sorted(training_rows, key=lambda r: r["day"])
    if len(rows) < 180:
        raise NoPrediction("fewer than 180 usable training days")
    raw_x = np.array([[r[name] for name in feature_names] for r in rows], dtype=np.float64)
    y = np.array([r["label"] for r in rows], dtype=np.float64)
    log_spread = np.log(np.maximum([r["txnsd"] for r in rows], 1))
    centers = raw_x.mean(axis=0)
    scales = raw_x.std(axis=0)
    scales = np.where(scales == 0, 1, scales)
    x = np.column_stack((np.ones(len(rows)), (raw_x - centers) / scales))
    coefficients = lstsq(x, y, cond=1e-12, lapack_driver="gelsd")[0]
    residual_sd = float(np.std(y - x @ coefficients, ddof=1))
    if residual_sd <= 0 or not isfinite(residual_sd):
        raise NoPrediction("no positive residual spread for EMOS start")
    initial = np.concatenate((coefficients, [log(residual_sd), 0.0]))
    zero_excess = "excess" in feature_names and all(r["excess"] == 0 for r in rows)
    if zero_excess:
        initial[1 + feature_names.index("excess")] = 0.0

    def objective(theta):
        try:
            with np.errstate(over="raise", divide="raise", invalid="raise"):
                mu = x @ theta[:-2]
                sd = np.exp(theta[-2] + theta[-1] * log_spread)
                z = (y - mu) / sd
                phi = np.exp(-z * z / 2) / sqrt(2 * pi)
                cdf = ndtr(z)
                score = np.mean(sd * (z * (2 * cdf - 1) + 2 * phi - 1 / sqrt(pi)))
                grad_mu = 1 - 2 * cdf
                grad_sd = (2 * phi - 1 / sqrt(pi)) * sd
                gradient = np.concatenate(
                    (x.T @ grad_mu / len(rows), [np.mean(grad_sd), np.mean(grad_sd * log_spread)])
                )
        except FloatingPointError as error:
            raise NoPrediction("nonfinite EMOS objective") from error
        if not np.isfinite(score) or not np.isfinite(gradient).all():
            raise NoPrediction("nonfinite EMOS objective")
        return float(score), gradient

    initial_objective = objective(initial)[0]
    result = minimize(
        objective,
        initial,
        method="L-BFGS-B",
        jac=True,
        options={"ftol": 1e-12, "gtol": 1e-7, "maxiter": 2000, "maxls": 50},
    )
    if not result.success:
        raise NoPrediction("EMOS optimizer did not converge: " + str(result.message))
    value = objective(result.x)[0]
    if value > initial_objective + 1e-10:
        raise NoPrediction("EMOS objective worsened from the least-squares start")
    if zero_excess and result.x[1 + feature_names.index("excess")] != 0:
        raise ValueError("All-zero excess coefficient changed")
    slopes = result.x[1:-2] / scales
    intercept = result.x[0] - float(slopes @ centers)
    return dict(
        parameters=tuple(float(v) for v in (intercept, *slopes, *result.x[-2:])),
        initial_objective=initial_objective,
        fitted_objective=value,
        all_zero_excess=zero_excess,
        training_count=len(rows),
    )


def nbm_row(rows, target, as_of, product, *, station="KNYC"):
    allowed = (13, 7) if product == "NBP" else (17, 16, 15, 14, 13, 12)
    visible = [
        r
        for r in rows
        if r.available_at <= as_of
        and r.station == station
        and r.target_date == target
        and r.cycle_at.date() == target - timedelta(days=1)
        and r.cycle_at.hour in allowed
    ]
    if not visible:
        raise NoPrediction("missing visible " + product + " input")
    cycle = max(r.cycle_at for r in visible)
    chosen = [r for r in visible if r.cycle_at == cycle]
    if len(chosen) != 1:
        raise ValueError("Ambiguous NBM cycle")
    return chosen[0]


def overnight_max(row):
    from kwb.stations import climate_bounds

    start, _end = climate_bounds(row.station, row.target_date)
    noon = datetime.combine(row.target_date, datetime.min.time(), UTC) + timedelta(hours=12)
    return max(
        getattr(row, f"tmp_{hour:02}")
        for hour in (6, 9, 12)
        if start
        <= datetime.combine(row.target_date, datetime.min.time(), UTC) + timedelta(hours=hour)
        <= noon
    )


class Baseline2:
    def __init__(self, nbm_store, forecast_store, climate_store, config):
        self.nbm_store, self.forecast_store, self.climate_store = (
            nbm_store,
            forecast_store,
            climate_store,
        )
        self.config = config
        self.last_training_ledger = []
        self.last_all_zero_excess = False

    def features(self, day, nbp, nbs, ndfd, *, station="KNYC"):
        cutoff = decision_time(day)
        names = set(self.config.inputs)
        values = {}
        if self.config.family in {"raw", "emos"} or "p50" in names:
            row = nbm_row(nbp.get(day, ()), day, cutoff, "NBP", station=station)
            values.update(txnmn=row.txnmn, txnsd=row.txnsd, p50=row.txnp5)
        if names & {"txn", "overnight_max", "excess"}:
            row = nbm_row(nbs.get(day, ()), day, cutoff, "NBS", station=station)
            overnight = overnight_max(row)
            values.update(
                txn=row.txn,
                overnight_max=max(row.txn, overnight),
                excess=max(0, overnight - row.txn),
            )
        if "ndfd" in names:
            values["ndfd"] = latest_forecast(ndfd.get(day, ()), cutoff).native_fahrenheit
        return values

    def predict(self, station: str, target_date: date, as_of: datetime) -> Distribution:
        as_of = aware_utc(as_of)
        if as_of != decision_time(target_date):
            raise ValueError("Only D-1 18:00 UTC is backfilled")
        self.last_training_ledger = []
        self.last_all_zero_excess = False
        nbp, nbs, ndfd = defaultdict(list), defaultdict(list), defaultdict(list)
        for accessor, grouped in (
            (self.nbm_store.get_nbp_forecasts, nbp),
            (self.nbm_store.get_nbs_forecasts, nbs),
            (self.forecast_store.get_forecasts, ndfd),
        ):
            for row in accessor(station, as_of):
                if row.available_at <= as_of:
                    grouped[row.target_date].append(row)
        current = self.features(target_date, nbp, nbs, ndfd, station=station)
        if self.config.family == "raw":
            return IntegerNormalHigh(
                float(current["txnmn"]), float(max(current["txnsd"], 1)), float(current["txnmn"]), 0
            )
        training = []
        for label in sorted(
            self.climate_store.get_climate_highs(station, as_of), key=lambda r: r.target_date
        ):
            day = label.target_date
            if label.available_at > as_of or not self.config.contains(day, target_date):
                continue
            if label.label is None:
                self.last_training_ledger.append(
                    {"day": str(day), "reason": "nonfinal or missing CLI high"}
                )
                continue
            try:
                values = self.features(day, nbp, nbs, ndfd, station=station)
            except NoPrediction as error:
                self.last_training_ledger.append({"day": str(day), "reason": str(error)})
                continue
            training.append(dict(day=str(day), label=label.label, **values))
        if self.config.family == "error":
            if len(training) < 30:
                raise NoPrediction("fewer than 30 usable errors")
            name = self.config.inputs[0]
            errors = [r["label"] - r[name] for r in training]
            center = current[name]
            return IntegerNormalHigh(
                center + fmean(errors), stdev(errors), float(center), len(errors)
            )
        self.last_all_zero_excess = (
            len(training) >= 180
            and "excess" in self.config.inputs
            and all(row["excess"] == 0 for row in training)
        )
        fitted = fit_emos(training, self.config.inputs)
        params = fitted.pop("parameters")
        center = params[0] + sum(
            b * current[name] for b, name in zip(params[1:-2], self.config.inputs, strict=True)
        )
        spread = exp(params[-2] + params[-1] * log(max(current["txnsd"], 1)))
        return IntegerNormalHigh(
            center, spread, float(current["txnmn"]), fit_parameters=params, **fitted
        )
