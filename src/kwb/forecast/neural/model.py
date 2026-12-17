"""The pooled forecaster uses a quarter's first-day cutoff for every refit."""

from datetime import date, datetime
from math import fsum

from kwb.forecast.base import Distribution
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.store import aware_utc


def quarter_start(day):
    return date(day.year, 1 + 3 * ((day.month - 1) // 3), 1)


class NeuralForecaster:
    def __init__(self, features, config, *, workers=1, on_fit=None):
        self.features, self.config, self.workers = features, config, workers
        self.fits = {}
        self.on_fit = on_fit
        self.last_training_ledger = []

    def predict(self, station: str, target_date: date, as_of: datetime) -> Distribution:
        from kwb.forecast.neural.training import fit_ensemble, load_network, predict_components

        as_of = aware_utc(as_of)
        if as_of != decision_time(target_date):
            raise ValueError("Only D-1 18:00 UTC is supported")
        try:
            row = self.features.row(
                station,
                target_date,
                as_of,
                feature_set=self.config.feature_set,
                rolling_errors=self.config.rolling_errors,
            )
            quarter = quarter_start(target_date)
            if quarter not in self.fits:
                rows = self.features.training_rows(
                    quarter,
                    decision_time(quarter),
                    feature_set=self.config.feature_set,
                    rolling_errors=self.config.rolling_errors,
                )
                fitted = fit_ensemble(rows, self.config, workers=self.workers)
                self.last_training_ledger = list(self.features.ledger)
                self.fits[quarter] = [(f, load_network(f, self.config)) for f in fitted]
                if self.on_fit:
                    self.on_fit(quarter, fitted, self.last_training_ledger)
            weights, means, scales = [], [], []
            for fit, network in self.fits[quarter]:
                w, m, s = predict_components(network, fit, row)
                weights.extend(v / len(self.config.seeds) for v in w)
                means.extend(m)
                scales.extend(s)
            # Close the computed simplex exactly; never clip CDF probabilities.
            total = fsum(weights)
            weights = [w / total for w in weights]
            weights[-1] = 1.0 - fsum(weights[:-1])
            return IntegerNormalMixture(
                tuple(weights),
                tuple(means),
                tuple(scales),
                row.anchor,
                self.fits[quarter][0][0]["stage2_row_count"],
            )
        except NoPrediction as error:
            self.last_training_ledger = [
                dict(station=station, day=str(target_date), reason=str(error))
            ]
            raise
