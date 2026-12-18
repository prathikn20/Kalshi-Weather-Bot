"""Child-process checks: pytest must never import torch into its parent process."""

import json
import math
import random
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean
from types import SimpleNamespace

from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.forecast.neural.config import STATIONS, NeuralConfig
from kwb.forecast.neural.features import FeatureRow, NeuralFeatures


class Bank:
    def __init__(self):
        self.nbp = []
        self.nbs = []
        self.ndfd = []
        self.labels = []

    def get_nbp_forecasts(self, station, as_of):
        return [r for r in self.nbp if r.station == station]

    def get_nbs_forecasts(self, station, as_of):
        return [r for r in self.nbs if r.station == station]

    def get_forecasts(self, station, as_of):
        return [r for r in self.ndfd if r.station == station]

    def get_climate_highs(self, station, as_of):
        latest = {}
        for r in sorted(self.labels, key=lambda r: r.available_at):
            if r.station == station and r.available_at <= as_of:
                latest[r.target_date] = r
        return list(latest.values())


def changed(row, **values):
    if hasattr(row, "model_copy"):
        return row.model_copy(update=values)
    return SimpleNamespace(**{**vars(row), **values})


def bank(count=320):
    b = Bank()
    for station in STATIONS:
        for i in range(count):
            day = date(2020, 9, 30) + timedelta(days=i)
            cutoff = decision_time(day)
            center = 60 + round(10 * math.sin(i / 30))
            common = dict(station=station, target_date=day)
            b.nbp.append(
                SimpleNamespace(
                    **common,
                    available_at=cutoff - timedelta(hours=3),
                    cycle_at=cutoff.replace(hour=13),
                    txnmn=center,
                    txnsd=2,
                    txnp1=center - 3,
                    txnp2=center - 2,
                    txnp5=center,
                    txnp7=center + 2,
                    txnp9=center + 3,
                )
            )
            b.nbs.append(
                SimpleNamespace(
                    **common,
                    available_at=cutoff - timedelta(minutes=15),
                    cycle_at=cutoff.replace(hour=17),
                    txn=center + 1,
                    xnd=2,
                    tmp_06=center + 2,
                    tmp_09=center,
                    tmp_12=center - 1,
                )
            )
            b.ndfd.append(
                SimpleNamespace(
                    **common,
                    available_at=cutoff - timedelta(minutes=20),
                    filename_time=cutoff - timedelta(hours=1),
                    native_fahrenheit=center - 1,
                    key=f"{station}-{day}",
                )
            )
            b.labels.append(
                SimpleNamespace(
                    **common, available_at=cutoff + timedelta(days=3), label=center + (i % 7) - 3
                )
            )
    return b


def engine(b, horizon):
    stores = {s: b for s in STATIONS}
    return NeuralFeatures(stores, stores, stores, horizon)


def synthetic(n=180):
    rng = random.Random(1234)
    rows = []
    for i in range(n):
        for j, s in enumerate(STATIONS):
            rows.append(
                FeatureRow(
                    s,
                    date(2021, 1, 1) + timedelta(days=i),
                    (0.0,) * 5,
                    (True,) * 5,
                    60.0,
                    60 + (j - 3) * 2 + rng.gauss(0, 0.7 + j * 0.3),
                )
            )
    return tuple(rows)


def future_generated():
    from kwb.forecast.neural.model import NeuralForecaster

    b = bank()
    target = date(2021, 7, 3)
    cutoff = decision_time(target)
    recipe = NeuralConfig("L", (32,), "mixture", seeds=(20261217,))
    expected = NeuralForecaster(engine(b, cutoff), recipe).predict("KNYC", target, cutoff).to_dict()
    for mode in ("alter", "remove", "add"):
        other = bank()
        for name in ("nbp", "nbs", "ndfd", "labels"):
            records = getattr(other, name)
            if mode == "remove":
                records[:] = [r for r in records if r.available_at <= cutoff]
            elif mode == "alter":
                for i, r in enumerate(records):
                    if r.available_at > cutoff:
                        fields = {
                            k: 999
                            for k in (
                                "txnmn",
                                "txn",
                                "native_fahrenheit",
                                "label",
                                "txnp1",
                                "tmp_09",
                            )
                            if hasattr(r, k)
                        }
                        records[i] = changed(r, **fields)
            else:
                r = records[50]
                fields = {
                    k: 999 for k in ("txnmn", "txn", "native_fahrenheit", "label") if hasattr(r, k)
                }
                records.append(
                    changed(r, available_at=cutoff + timedelta(microseconds=1), **fields)
                )
        actual = (
            NeuralForecaster(engine(other, cutoff), recipe)
            .predict("KNYC", target, cutoff)
            .to_dict()
        )
        assert actual == expected, mode


def own_forecasts():
    b = bank()
    target = date(2021, 7, 1)
    old = date(2021, 2, 5)
    for attr, fields in [
        ("nbp", dict(txnmn=999)),
        ("nbs", dict(txn=999)),
        ("ndfd", dict(native_fahrenheit=999)),
    ]:
        values = getattr(b, attr)
        original = next(r for r in values if r.station == "KNYC" and r.target_date == old)
        if attr == "nbp":
            extra = dict(cycle_at=original.cycle_at + timedelta(hours=6))
        elif attr == "nbs":
            extra = dict(cycle_at=original.cycle_at + timedelta(hours=1))
        else:
            extra = dict(filename_time=original.filename_time + timedelta(hours=6))
        values.append(
            changed(
                original, available_at=decision_time(old) + timedelta(hours=6), **extra, **fields
            )
        )
    e = engine(b, decision_time(target))
    rows = e.training_rows(target, decision_time(target), feature_set="S")
    row = next(r for r in rows if r.station == "KNYC" and r.day == old)
    assert max(row.values) < 100
    assert row.anchor < 100


def rolling():
    b = bank()
    day = date(2021, 3, 15)
    cutoff = decision_time(day)
    expected = engine(b, cutoff).row("KNYC", day, cutoff, feature_set="L")
    records = [r for r in b.labels if r.station == "KNYC" and r.target_date < day]
    for r in records[-32:]:
        b.labels.append(changed(r, available_at=cutoff + timedelta(microseconds=1), label=999))
    b.labels.append(
        SimpleNamespace(
            station="KNYC",
            target_date=day - timedelta(days=1),
            available_at=cutoff - timedelta(hours=1),
            label=None,
        )
    )
    actual = engine(b, cutoff).row("KNYC", day, cutoff, feature_set="L")
    assert actual.values[-2:] == expected.values[-2:]
    eligible = [
        r
        for r in b.get_climate_highs("KNYC", cutoff)
        if r.label is not None and r.target_date < day
    ]
    errors = [
        r.label - engine(b, cutoff).anchor("KNYC", r.target_date)
        for r in sorted(eligible, key=lambda r: r.target_date)
    ]
    assert actual.values[-2:] == (fmean(errors[-10:]), fmean(errors[-30:]))


def split():
    from kwb.forecast.neural.training import split_training_dates

    rows = synthetic()
    a, b = split_training_dates(rows)
    assert not {r.day for r in a} & {r.day for r in b}
    days = sorted({r.day for r in rows})
    assert {r.day for r in b} == set(days[-math.ceil(len(days) * 0.15) :])
    assert {r.station for r in a} == set(STATIONS)
    assert {r.station for r in b} == set(STATIONS)


def fit_file(path):
    from kwb.forecast.neural.distributions import IntegerNormalMixture
    from kwb.forecast.neural.training import fit_ensemble, load_network, predict_components

    recipe = NeuralConfig("S", (32,), "normal", seeds=(20261217,))
    rows = synthetic()
    fits = fit_ensemble(rows, recipe)
    fit = fits[0]
    w, m, sd = predict_components(load_network(fit, recipe), fit, rows[-1])
    dist = IntegerNormalMixture(tuple(w), tuple(m), tuple(sd), rows[-1].anchor, len(rows))
    output = dict(
        fits=fits, prediction=dist.to_dict(), cdf=[dist.cdf(x / 10) for x in range(400, 850)]
    )
    Path(path).write_text(json.dumps(output, sort_keys=True))


def parallel():
    from kwb.forecast.neural.training import fit_ensemble

    recipe = NeuralConfig("S", (32,), "mixture", seeds=(20261217, 20261218))
    rows = synthetic()
    assert fit_ensemble(rows, recipe, workers=1) == fit_ensemble(rows, recipe, workers=2)


def crps():
    import numpy as np
    import torch

    from kwb.forecast.neural.loss import normal_mixture_crps

    for k in (1, 2):
        for y in (-8.0, 0.0, 12.0):
            means = torch.tensor([[-1.0, 2.0][:k]], dtype=torch.float64, requires_grad=True)
            scales = torch.tensor([[0.7, 2.3][:k]], dtype=torch.float64, requires_grad=True)
            logits = torch.tensor([[0.2, -0.7][:k]], dtype=torch.float64, requires_grad=True)
            obs = torch.tensor([y], dtype=torch.float64)
            score = normal_mixture_crps(logits.softmax(-1), means, scales, obs).sum()
            score.backward()
            grid = np.linspace(-30, 40, 140001)
            w = logits.softmax(-1).detach().numpy()[0]
            cdf = np.array(
                [
                    sum(
                        wi * math.erfc((mi - x) / (si * 2**0.5)) / 2
                        for wi, mi, si in zip(
                            w, means.detach().numpy()[0], scales.detach().numpy()[0], strict=True
                        )
                    )
                    for x in grid
                ]
            )
            numeric = np.trapezoid((cdf - (grid >= y)) ** 2, grid)
            assert abs(float(score.detach()) - numeric) < 0.0006
            for parameter in (means, scales, logits):
                for i in range(k):
                    with torch.no_grad():
                        parameter[0, i] += 1e-5
                    plus = float(
                        normal_mixture_crps(logits.softmax(-1), means, scales, obs).detach()
                    )
                    with torch.no_grad():
                        parameter[0, i] -= 2e-5
                    minus = float(
                        normal_mixture_crps(logits.softmax(-1), means, scales, obs).detach()
                    )
                    with torch.no_grad():
                        parameter[0, i] += 1e-5
                    assert abs((plus - minus) / 2e-5 - float(parameter.grad[0, i])) < 1e-7


def cdf():
    from kwb.forecast.neural.distributions import IntegerNormalMixture

    a = IntegerNormalMixture((0.3, 0.7), (-3.0, 5.0), (0.7, 2.0), 0.0, 100)
    b = IntegerNormalMixture((1.0,), (0.0,), (3.0,), 0.0, 100)
    combined = IntegerNormalMixture((0.15, 0.35, 0.5), (-3.0, 5.0, 0.0), (0.7, 2.0, 3.0), 0.0, 100)
    last = 0.0
    for i in range(-400, 400):
        x = i / 10
        v = combined.cdf(x)
        assert last <= v <= 1
        assert v == combined.cdf(math.floor(x) + 0.99)
        assert abs(v - (a.cdf(x) + b.cdf(x)) / 2) < 1e-15
        last = v
    assert combined.cdf(-math.inf) == 0 and combined.cdf(math.inf) == 1
    try:
        IntegerNormalMixture((0.5, 0.5000000000000002), (0.0, 1.0), (1.0, 1.0), 0.0, 100)
    except ValueError:
        pass
    else:
        raise AssertionError("non-unit weights could exceed one in the far tail")
    try:
        combined.cdf(math.nan)
    except ValueError:
        pass
    else:
        raise AssertionError("NaN accepted")


def embedding():
    from kwb.forecast.neural.training import fit_ensemble, load_network, predict_components

    rows = synthetic(240)
    scores = []
    for enabled in (True, False):
        c = NeuralConfig("S", (32,), "normal", seeds=(20261217,), station_embedding=enabled)
        fit = fit_ensemble(rows, c)[0]
        model = load_network(fit, c)
        mean_errors, scale_errors = [], []
        for j, s in enumerate(STATIONS):
            row = replace(rows[0], station=s)
            _, mu, sd = predict_components(model, fit, row)
            mean_errors.append(abs(mu[0] - (60 + (j - 3) * 2)))
            scale_errors.append(abs(sd[0] - (0.7 + j * 0.3)))
        scores.append((fmean(mean_errors), fmean(scale_errors)))
    print(scores)
    assert scores[0][0] < 0.7 and scores[0][1] < 0.5
    assert scores[0][0] < scores[1][0] and scores[0][1] < scores[1][1]


def missing():
    from kwb.forecast.neural.model import NeuralForecaster

    day = date(2021, 7, 3)
    for attr in ("nbp", "nbs", "ndfd"):
        b = bank()
        setattr(
            b,
            attr,
            [r for r in getattr(b, attr) if not (r.station == "KNYC" and r.target_date == day)],
        )
        model = NeuralForecaster(engine(b, decision_time(day)), NeuralConfig("S", (32,), "normal"))
        try:
            model.predict("KNYC", day, decision_time(day))
        except NoPrediction as error:
            assert model.last_training_ledger and str(error)
        else:
            raise AssertionError("missing input produced prediction")
    for attr, fields in (
        ("nbp", ("txnmn", "txnsd", "txnp1", "txnp2", "txnp5", "txnp7", "txnp9")),
        ("nbs", ("txn", "xnd", "tmp_06", "tmp_09", "tmp_12")),
        ("ndfd", ("native_fahrenheit",)),
    ):
        for field in fields:
            b = bank()
            for i, r in enumerate(getattr(b, attr)):
                if r.station == "KNYC" and r.target_date == day:
                    getattr(b, attr)[i] = changed(r, **{field: None})
            model = NeuralForecaster(
                engine(b, decision_time(day)), NeuralConfig("L", (32,), "normal")
            )
            try:
                model.predict("KNYC", day, decision_time(day))
            except NoPrediction as error:
                assert field in str(error) and model.last_training_ledger
            else:
                raise AssertionError("missing eligible field produced prediction: " + field)
    b = bank()
    for i, r in enumerate(b.nbs):
        if r.station in ("KDEN", "KLAX"):
            b.nbs[i] = changed(r, tmp_06=None)
    e = engine(b, decision_time(day))
    for s in ("KDEN", "KLAX"):
        row = e.row(s, day, decision_time(day), feature_set="L")
        assert row.values[11] == 0 and not row.eligible[11]
    try:
        engine(bank(), decision_time(date(2020, 10, 10))).row(
            "KNYC", date(2020, 10, 10), decision_time(date(2020, 10, 10)), feature_set="L"
        )
    except NoPrediction:
        pass
    else:
        raise AssertionError("rolling history silently filled")


def stage_two():
    import torch

    from kwb.forecast.neural import training as t

    rows = tuple(
        replace(r, values=(float(i // 7), float(i % 7) / 10, 0.0, 0.0, 0.0))
        for i, r in enumerate(synthetic())
    )
    config = NeuralConfig("S", (32,), "normal", seeds=(20261217,))
    fitted = t.fit_ensemble(rows, config)[0]
    assert fitted["stage2_dates"] == [str(d) for d in sorted({r.day for r in rows})]
    assert fitted["stage2_row_count"] == len(rows)
    assert fitted["stage2_epochs"] == max(1, fitted["best_epoch"])
    t.deterministic(config.seeds[0])
    net = t.build_network(config, len(rows[0].values))
    opt = t.optimizer(net)
    mean, sd = t.scaling(rows)
    data = t.tensors(rows)
    for _ in range(max(1, fitted["best_epoch"])):
        t.step(net, opt, data, mean, sd)
    expected = {k: v.tolist() for k, v in net.state_dict().items()}
    assert fitted["state"] == expected
    assert fitted["centers"] == mean.tolist() and fitted["scales"] == sd.tolist()
    loaded = t.load_network(fitted, config)
    assert t.predict_components(loaded, fitted, rows[0]) == t.predict_components(
        net, fitted, rows[0]
    )
    # Independent manual stage two must drive the forecaster's public CDF too.
    from kwb.forecast.neural.distributions import IntegerNormalMixture
    from kwb.forecast.neural.model import NeuralForecaster, quarter_start

    class Features:
        def row(self, *args, **kwargs):
            return rows[0]

    model = NeuralForecaster(Features(), config)
    day = date(2021, 7, 3)
    model.fits[quarter_start(day)] = [(fitted, loaded)]
    w, m, s = t.predict_components(net, fitted, rows[0])
    expected_dist = IntegerNormalMixture(tuple(w), tuple(m), tuple(s), 60.0, len(rows))
    actual = model.predict("KNYC", day, decision_time(day))
    assert actual.to_dict() == expected_dist.to_dict()
    assert torch.get_num_threads() == 1


def real_future(root):
    from kwb.eval.neural import setup
    from kwb.forecast.neural.model import NeuralForecaster

    horizon = decision_time(date(2024, 10, 23))
    features, *_ = setup(Path(root), horizon)
    # Mutate accessor-visible copies; no stored data or frozen baseline is changed.
    for day in (date(2023, 2, 16), date(2024, 10, 10)):
        cutoff = decision_time(day)
        for mode in ("remove", "alter", "add"):
            nbm, forecasts, climate = {}, {}, {}
            for station in STATIONS:
                b = Bank()
                for name, group in zip(
                    ("nbp", "nbs", "ndfd"), features.grouped[station], strict=True
                ):
                    records = [r for values in group.values() for r in values]
                    if mode == "remove":
                        records = [r for r in records if r.available_at <= cutoff]
                    elif mode == "alter":
                        records = [
                            changed(
                                r,
                                **{
                                    k: 999
                                    for k in (
                                        "txnmn",
                                        "txn",
                                        "native_fahrenheit",
                                        "txnp1",
                                        "tmp_09",
                                    )
                                    if hasattr(r, k)
                                },
                            )
                            if r.available_at > cutoff
                            else r
                            for r in records
                        ]
                    else:
                        r = next(r for r in records if r.target_date == day)
                        records.append(changed(r, available_at=cutoff + timedelta(microseconds=1)))
                    setattr(b, name, records)
                from kwb.store import Store

                labels = Store(Path(root) / "data/climate").get_climate_issuances(station, horizon)
                b.labels = [
                    changed(r, high_f=999) if mode == "alter" and r.available_at > cutoff else r
                    for r in labels
                ]
                if mode == "remove":
                    b.labels = [r for r in b.labels if r.available_at <= cutoff]
                nbm[station] = forecasts[station] = climate[station] = b
            variant = NeuralFeatures(nbm, forecasts, climate, horizon)
            for config in (
                NeuralConfig("S", (32,), "normal", seeds=(20261217,)),
                NeuralConfig("L", (64, 32), "mixture", seeds=(20261217,)),
            ):
                # Refit compares all stage-two weights, scalers and epoch metadata.
                from kwb.forecast.neural.model import quarter_start

                q = quarter_start(day)
                a = features.training_rows(q, decision_time(q), feature_set=config.feature_set)
                b = variant.training_rows(q, decision_time(q), feature_set=config.feature_set)
                assert a == b
                expected = NeuralForecaster(features, config)
                actual = NeuralForecaster(variant, config)
                for station in STATIONS:
                    assert (
                        expected.predict(station, day, cutoff).to_dict()
                        == actual.predict(station, day, cutoff).to_dict()
                    )


def cpu():
    import torch

    assert torch.version.cuda is None
    if sys.platform == "linux":
        assert torch.__version__.endswith("+cpu")


def stage_two_cutoff():
    b = bank()
    day = date(2021, 7, 1)
    cutoff = decision_time(day)
    e = engine(b, cutoff)
    rows = e.training_rows(day, cutoff, feature_set="L")
    expected = {
        (r.station, r.target_date): r
        for r in b.labels
        if r.available_at <= cutoff and r.target_date < day
    }
    assert rows
    for r in rows:
        assert (r.station, r.day) in expected
        assert r.label == expected[r.station, r.day].label
        assert expected[r.station, r.day].available_at <= cutoff
    # The stage-two trainer must receive exactly these rows, including stage-one holdout dates.
    from kwb.forecast.neural.training import fit_ensemble

    fit = fit_ensemble(rows, NeuralConfig("L", (32,), "normal", seeds=(20261217,)))[0]
    assert fit["stage2_dates"] == [str(d) for d in sorted({r.day for r in rows})]
    assert fit["stage2_row_count"] == len(rows)


def scaling_dates():
    from kwb.forecast.neural.training import scaling, split_training_dates

    rows = list(synthetic())
    # Give the chronological holdout distinct values; structural ineligibility is explicit.
    rows = [
        replace(
            r,
            values=(1000.0 if i // 7 >= 153 else float(i // 7), 99.0, 0.0, 0.0, 0.0),
            eligible=(True, False, True, True, True),
        )
        for i, r in enumerate(rows)
    ]
    first, holdout = split_training_dates(rows)
    mean, sd = scaling(first)
    all_mean, all_sd = scaling(rows)
    assert abs(float(mean[0]) - 76.0) < 1e-12
    assert float(mean[1]) == 0 and float(sd[1]) == 1
    assert float(all_mean[0]) > float(mean[0]) + 100
    assert float(all_sd[0]) > float(sd[0])
    assert not {r.day for r in first} & {r.day for r in holdout}


def optional_imports():
    import importlib
    from importlib.abc import MetaPathFinder

    class BlockOptional(MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] in ("torch", "scipy"):
                raise ModuleNotFoundError(fullname, name=fullname)
            return None

    sys.meta_path.insert(0, BlockOptional())
    for path in sorted(Path("src/kwb").rglob("*.py")):
        parts = path.with_suffix("").parts[1:]
        module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        importlib.import_module(module)
    assert "torch" not in sys.modules and "scipy" not in sys.modules


def quarters():
    from kwb.forecast.neural.model import NeuralForecaster

    config = NeuralConfig("S", (32,), "normal", seeds=(20261217,))
    days = (date(2021, 7, 20), date(2021, 4, 15), date(2021, 7, 3))
    original = bank()
    altered = bank()
    # This revision is visible by July 20 but was unavailable to July's fit.
    old = next(
        r for r in altered.labels if r.station == "KNYC" and r.target_date == date(2021, 2, 1)
    )
    altered.labels.append(
        changed(
            old, label=999, available_at=decision_time(date(2021, 7, 1)) + timedelta(microseconds=1)
        )
    )
    models = []
    traces = []
    for source in (original, altered):
        features = engine(source, decision_time(days[0]))
        trace = []
        method = features.training_rows

        def traced(
            refit_date, as_of, *, feature_set, rolling_errors=True, method=method, trace=trace
        ):
            trace.append((refit_date, as_of))
            return method(refit_date, as_of, feature_set=feature_set, rolling_errors=rolling_errors)

        features.training_rows = traced
        models.append(NeuralForecaster(features, config))
        traces.append(trace)
    for day in days:
        expected = models[0].predict("KNYC", day, decision_time(day)).to_dict()
        actual = models[1].predict("KNYC", day, decision_time(day)).to_dict()
        assert actual == expected
        fresh = NeuralForecaster(engine(original, decision_time(days[0])), config)
        assert fresh.predict("KNYC", day, decision_time(day)).to_dict() == expected
    expected_trace = [
        (date(2021, 7, 1), decision_time(date(2021, 7, 1))),
        (date(2021, 4, 1), decision_time(date(2021, 4, 1))),
    ]
    assert traces == [expected_trace, expected_trace]


def date_balance():
    import torch

    from kwb.forecast.baseline2 import gaussian_crps
    from kwb.forecast.neural.training import objective, scaling, tensors

    a = FeatureRow("KNYC", date(2021, 1, 1), (0.0,), (True,), 0.0, 1.0)
    rows = (
        a,
        *(
            FeatureRow(station, date(2021, 1, 2), (4.0,), (True,), 0.0, 4.0)
            for station in STATIONS[:3]
        ),
    )
    data = tensors(rows)
    assert data[-1].tolist() == [0.5, 1 / 6, 1 / 6, 1 / 6]
    mean, sd = scaling(rows)
    assert abs(float(mean[0]) - 2) < 1e-12 and abs(float(sd[0]) - 2) < 1e-12

    class Constant:
        def __call__(self, x, station, anchor):
            return (
                torch.ones((len(x), 1), dtype=torch.float64),
                torch.zeros((len(x), 1), dtype=torch.float64),
                torch.ones((len(x), 1), dtype=torch.float64),
            )

    expected = (gaussian_crps(0, 1, 1) + gaussian_crps(0, 1, 4)) / 2
    assert abs(float(objective(Constant(), data, mean, sd)) - expected) < 1e-12


if __name__ == "__main__":
    globals()[sys.argv[1]](*sys.argv[2:])
