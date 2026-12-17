"""Conditional single test run: all distributions freeze before scoring-label reads."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from kwb.eval import blend, candle_comparison, market_comparison
from kwb.eval.baseline1 import TEST_END, TEST_START, dates, score_prediction
from kwb.eval.neural import Resources, claim_test, setup, verify_config
from kwb.eval.neural_comparison import describe, paired_crps, seven_city_panel, station_crps
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.forecast.neural.config import STATIONS, NeuralConfig
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.forecast.neural.model import NeuralForecaster
from kwb.parse.settlements import exception_events
from kwb.stations import configured
from kwb.store import Store, atomic_json


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def freeze_predictions(root, output, commit, config, workers, *, features=None, guard=None):
    if features is None:
        features, *_ = setup(root, decision_time(TEST_END))
    epochs = {}

    def fitted(quarter, fits, ledger):
        if guard:
            guard.check(5_000_000)
        epochs[str(quarter)] = [{k: v for k, v in f.items() if k != "state"} for f in fits]
        atomic_json(output / "fits" / f"{quarter}.json", dict(fits=fits, training_ledger=ledger))
        atomic_json(output / "epochs.json", epochs)

    model = NeuralForecaster(features, config, workers=workers, on_fit=fitted)
    predictions, ledger = [], []
    for day in dates(TEST_START, TEST_END):
        for station in STATIONS:
            try:
                distribution = model.predict(station, day, decision_time(day))
                predictions.append(
                    dict(
                        station=station,
                        day=str(day),
                        as_of=decision_time(day).isoformat(),
                        config_commit=commit,
                        distribution=distribution.to_dict(),
                    )
                )
            except NoPrediction as error:
                ledger.append(dict(station=station, day=str(day), reason=str(error)))
        # Persist successes even on days with missing final labels; no scoring lookup here.
        atomic_json(
            output / "predictions.json", dict(config_commit=commit, predictions=predictions)
        )
    atomic_json(output / "prediction-ledger.json", dict(rows=ledger))
    atomic_json(
        output / "frozen-manifest.json",
        dict(config_commit=commit, files={"predictions.json": sha(output / "predictions.json")}),
    )
    for name in ("predictions.json", "prediction-ledger.json", "frozen-manifest.json"):
        (output / name).chmod(0o444)
    return predictions


def score_test_once(root, output, config_path, commit, workers):
    commit = verify_config(config_path, commit)
    document = json.loads(config_path.read_bytes())
    if not document["validation_beats_baseline2"]:
        raise ValueError("Test cannot run after a losing validation")
    guard = Resources(root, Path.cwd())
    guard.check(100_000_000)
    claim_test(root, output, commit)
    config = NeuralConfig.from_dict(document["selected"])
    predictions = freeze_predictions(root, output, commit, config, workers, guard=guard)
    now = datetime.now(UTC)
    # This is the first scoring-label lookup in this one-time experiment.
    labels = {
        s: {str(r.target_date): r for r in Store(root / "data/climate").get_climate_highs(s, now)}
        for s in STATIONS
    }
    rows, ledger = [], []
    for prediction in predictions:
        s, d = prediction["station"], prediction["day"]
        label = labels[s].get(d)
        if label is None or label.label is None:
            ledger.append(dict(station=s, day=d, reason="final CLI label unavailable"))
            continue
        from datetime import date

        dist = IntegerNormalMixture.from_dict(prediction["distribution"])
        rows.append(
            dict(
                station=s,
                observation=label.label,
                **score_prediction(dist, label.label, date.fromisoformat(d)),
            )
        )
    baseline = []
    references = {}
    for station in STATIONS:
        directory = root / (
            "state/phase3-baseline2/pr2-test"
            if station == "KNYC"
            else f"state/phase3-cities/test/{station}"
        )
        manifest = json.loads((directory / "frozen-manifest.json").read_bytes())
        if any(sha(directory / name) != digest for name, digest in manifest["files"].items()):
            raise ValueError("STOP: frozen Baseline 2 integrity changed")
        baseline.extend(
            dict(station=station, **r)
            for r in json.loads((directory / "report.json").read_bytes())["rows"]
        )
        references[station] = manifest
    paired = paired_crps(rows, baseline)
    report = dict(
        config_commit=commit,
        label_as_of=now.isoformat(),
        rows=rows,
        ledger=ledger,
        **paired,
        secondary_crps=station_crps(paired["paired"], STATIONS),
        descriptive=describe(rows),
        baseline_references=references,
    )
    atomic_json(output / "report.json", report)
    comparisons = compare_markets(root, output, now)
    atomic_json(output / "exploratory.json", comparisons)
    files = {
        name: sha(output / name)
        for name in (
            "predictions.json",
            "prediction-ledger.json",
            "epochs.json",
            "report.json",
            "exploratory.json",
        )
    }
    # Publish a separate final manifest; frozen predictions remain read-only.
    atomic_json(output / "final-manifest.json", dict(config_commit=commit, files=files))
    for name in (*files, "final-manifest.json"):
        (output / name).chmod(0o444)
    return report


def compare_markets(root, output, now):
    snapshots = Store(root / "data/kalshi")
    exceptions = exception_events(Path("config/settlement_exceptions.csv"))
    reports = {"collected": {}, "candles": {}}
    for station in STATIONS:
        series = configured()[station]["series"]
        if station == "KNYC":
            gates = {
                key: json.loads(
                    (root / f"state/phase3-baseline2/pr2-comparisons/gate-{key}.json").read_bytes()
                )
                for key in ("a", "b")
            }
            candles = Store(root / "data/kalshi_candles")
        else:
            gates = json.loads((root / f"state/phase3-cities/gates/{station}.json").read_bytes())
            candles = Store(root / "data/kalshi_candles_cities")
        observed = snapshots.get_observed_target_dates(series, now)
        start = max(TEST_START, min(observed)) if observed else TEST_END
        reports["collected"][station] = market_comparison.collected_comparison(
            snapshots,
            Store(output),
            dates(start, TEST_END),
            now,
            exceptions,
            station=station,
            series=series,
            distribution_loader=IntegerNormalMixture.from_dict,
        )
        reports["candles"][station] = candle_comparison.run_history(
            candles,
            snapshots,
            Store(output),
            gates["a"],
            gates["b"],
            run_time=now,
            start=TEST_START,
            end=TEST_END,
            exceptions=exceptions,
            station=station,
            series=series,
            distribution_loader=IntegerNormalMixture.from_dict,
        )
    panel = seven_city_panel(reports["candles"], STATIONS)
    # descriptive=True permits NYC in this new, explicitly exploratory seven-city use.
    experiment = blend.experiment(panel, descriptive=True)
    families = {}
    for cohort, current in reports.items():
        results = {
            s: blend.inference(
                [r["model_brier"] - r["market_brier"] for r in current[s]["rows"]], seed=20261215
            )
            for s in STATIONS
        }
        adjusted = blend.holm_adjust([results[s]["p_two_sided"] for s in STATIONS])
        for s, p in zip(STATIONS, adjusted, strict=True):
            results[s]["holm_p"] = p
        families[cohort] = results
    return dict(
        exploratory=True, reports=reports, brier_families=families, blend=experiment, panel=panel
    )
