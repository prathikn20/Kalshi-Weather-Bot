"""Point-in-time feature construction, only through existing store accessors."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from math import cos, isfinite, pi, sin
from statistics import fmean

from kwb.forecast.baseline2 import nbm_row, overnight_max
from kwb.forecast.baselines import NoPrediction, decision_time, latest_forecast
from kwb.forecast.neural.config import STATIONS
from kwb.stations import climate_bounds, get_station

START = date(2020, 9, 30)


def require_fields(row, names):
    for name in names:
        value = getattr(row, name, None)
        if value is None or not isfinite(value):
            raise NoPrediction("missing or nonfinite required neural input: " + name)


@dataclass(frozen=True)
class FeatureRow:
    station: str
    day: date
    values: tuple[float, ...]
    eligible: tuple[bool, ...]
    anchor: float
    label: float | None = None


class NeuralFeatures:
    def __init__(self, nbm_stores, forecast_stores, climate_stores, horizon):
        self.climate = climate_stores
        self.grouped = {}
        self.cache = {}
        self.ledger = []
        for station in STATIONS:
            groups = []
            for accessor in (
                nbm_stores[station].get_nbp_forecasts,
                nbm_stores[station].get_nbs_forecasts,
                forecast_stores[station].get_forecasts,
            ):
                grouped = defaultdict(list)
                for row in accessor(station, horizon):
                    grouped[row.target_date].append(row)
                groups.append(grouped)
            self.grouped[station] = groups

    def anchor(self, station, day):
        cutoff = decision_time(day)
        _, nbs, ndfd = self.grouped[station]
        short = nbm_row(nbs.get(day, ()), day, cutoff, "NBS", station=station)
        forecast = latest_forecast(ndfd.get(day, ()), cutoff)
        require_fields(short, ("txn",))
        require_fields(forecast, ("native_fahrenheit",))
        txn, ndfd_value = short.txn, forecast.native_fahrenheit
        return (txn + ndfd_value) / 2

    def row(self, station, target_date, as_of, *, feature_set, rolling_errors=True):
        if as_of != decision_time(target_date):
            raise ValueError("Only D-1 18:00 UTC is supported")
        key = station, target_date, feature_set, rolling_errors
        if key in self.cache:
            return self.cache[key]
        nbp, nbs, ndfd = self.grouped[station]
        p = nbm_row(nbp.get(target_date, ()), target_date, as_of, "NBP", station=station)
        s = nbm_row(nbs.get(target_date, ()), target_date, as_of, "NBS", station=station)
        forecast = latest_forecast(ndfd.get(target_date, ()), as_of)
        require_fields(forecast, ("native_fahrenheit",))
        require_fields(p, ("txnmn", "txnsd"))
        start, _ = climate_bounds(station, target_date)
        required_tmp = tuple(f"tmp_{hour:02}" for hour in (6, 9, 12) if hour >= start.hour)
        require_fields(s, ("txn", *required_tmp))
        if feature_set == "L":
            require_fields(p, ("txnp1", "txnp2", "txnp5", "txnp7", "txnp9"))
            require_fields(s, ("xnd",))
        n = forecast.native_fahrenheit
        anchor = (n + s.txn) / 2
        values = [n, p.txnmn, s.txn, max(0, overnight_max(s) - s.txn), p.txnsd]
        eligible = [True] * len(values)
        if feature_set == "L":
            values.extend((p.txnp1, p.txnp2, p.txnp5, p.txnp7, p.txnp9, s.xnd))
            eligible.extend([True] * 6)
            start, _ = climate_bounds(station, target_date)
            for hour in (6, 9, 12):
                use = hour >= start.hour
                values.append(getattr(s, f"tmp_{hour:02}") if use else 0)
                eligible.append(use)
            days = (date(target_date.year + 1, 1, 1) - date(target_date.year, 1, 1)).days
            angle = 2 * pi * (target_date.timetuple().tm_yday - 1) / days
            site = get_station(station)
            values.extend((sin(angle), cos(angle), site.latitude, site.longitude))
            eligible.extend([True] * 4)
            if rolling_errors:
                errors = []
                for label in self.climate[station].get_climate_highs(station, as_of):
                    if (
                        label.available_at > as_of
                        or label.target_date >= target_date
                        or label.label is None
                        or label.target_date < START
                    ):
                        continue
                    try:
                        error = label.label - self.anchor(station, label.target_date)
                    except NoPrediction:
                        continue
                    errors.append((label.target_date, error))
                errors.sort()
                if len(errors) < 30:
                    raise NoPrediction("fewer than 30 visible final anchor errors")
                values.extend(
                    (fmean(e for _, e in errors[-10:]), fmean(e for _, e in errors[-30:]))
                )
                eligible.extend([True, True])
        elif feature_set != "S":
            raise ValueError("Unknown feature set")
        if any(v is None or not isfinite(v) for v in values):
            raise NoPrediction("missing or nonfinite required neural input")
        result = FeatureRow(
            station, target_date, tuple(map(float, values)), tuple(eligible), anchor
        )
        self.cache[key] = result
        return result

    def training_rows(self, refit_date, as_of, *, feature_set, rolling_errors=True):
        from dataclasses import replace

        if as_of != decision_time(refit_date):
            raise ValueError("Refit cutoff differs from first-day decision time")
        self.ledger = []
        rows = []
        for station in STATIONS:
            for label in self.climate[station].get_climate_highs(station, as_of):
                if not START <= label.target_date < refit_date or label.available_at > as_of:
                    continue
                try:
                    if label.label is None:
                        raise NoPrediction("nonfinal or missing CLI label")
                    row = self.row(
                        station,
                        label.target_date,
                        decision_time(label.target_date),
                        feature_set=feature_set,
                        rolling_errors=rolling_errors,
                    )
                    rows.append(replace(row, label=float(label.label)))
                except NoPrediction as error:
                    self.ledger.append(
                        dict(station=station, day=str(label.target_date), reason=str(error))
                    )
        return tuple(sorted(rows, key=lambda r: (r.day, r.station)))
