"""Conditional single test run: all distributions freeze before scoring-label reads."""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

from kwb.eval import blend, candle_comparison, market_comparison
from kwb.eval.baseline1 import TEST_END, TEST_START, dates, score_prediction
from kwb.eval.neural import Resources, claim_test, setup, verify_config
from kwb.eval.neural_comparison import describe, paired_crps, seven_city_panel, station_crps
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.forecast.neural.config import STATIONS, NeuralConfig
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.forecast.neural.model import NeuralForecaster
from kwb.parse.settlements import exception_events
from kwb.stations import configured
from kwb.store import Store, atomic_json, aware_utc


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
    freeze_predictions(root, output, commit, config, workers, guard=guard)
    claim = json.loads((root / "state/phase3-neural/registry/test-started.json").read_bytes())
    return finalize(root, output, commit, aware_utc(datetime.fromisoformat(claim["started_at"])))


def scoring_distribution(values):
    dist = IntegerNormalMixture.from_dict(values)
    if len(dist.weights) == 1:
        # Preserve the legacy deterministic integration bounds for an identical CDF.
        return IntegerNormalHigh(
            dist.means[0], dist.scales[0], dist.raw_forecast, dist.training_count
        )
    return dist


def finalize(root, output, commit, as_of, *, label_times=None, market_times=None):
    """Publish one frozen experiment; no model, fit or prediction code is called."""
    now = aware_utc(as_of)
    manifest = json.loads((output / "frozen-manifest.json").read_bytes())
    if (
        manifest["config_commit"] != commit
        or sha(output / "predictions.json") != manifest["files"]["predictions.json"]
    ):
        raise ValueError("Frozen experiment integrity mismatch")
    predictions = [
        r for station in STATIONS for r in Store(output).get_frozen_predictions(station, now)
    ]
    predictions.sort(key=lambda r: (r["day"], r["station"]))
    # Scoring reads follow frozen-input integrity checks and use the pinned cutoff.
    labels = {
        s: {
            str(r.target_date): r
            for r in Store(root / "data/climate").get_climate_highs(
                s, (label_times or {}).get(s, now)
            )
        }
        for s in STATIONS
    }
    rows, ledger = [], []
    for prediction in predictions:
        s, d = prediction["station"], prediction["day"]
        label = labels[s].get(d)
        if label is None or label.label is None:
            ledger.append(dict(station=s, day=d, reason="final CLI label unavailable"))
            continue
        dist = scoring_distribution(prediction["distribution"])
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
        label_as_of_by_station={s: (label_times or {}).get(s, now).isoformat() for s in STATIONS},
        rows=rows,
        cli_label_ledger=ledger,
        **paired,
        secondary_crps=station_crps(paired["paired"], STATIONS),
        descriptive=describe(rows),
        baseline_references=references,
    )
    atomic_json(output / "report.json", report)
    comparisons = compare_markets(root, output, now, market_times=market_times)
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
    if (output / "recovery-started.json").exists():
        files["recovery-started.json"] = sha(output / "recovery-started.json")
    # Publish a separate final manifest; frozen predictions remain read-only.
    atomic_json(output / "final-manifest.json", dict(config_commit=commit, files=files))
    for name in (*files, "final-manifest.json"):
        if name != "predictions.json":
            (output / name).chmod(0o444)
    return report


def compare_markets(root, output, now, *, market_times=None):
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
        times = (market_times or {}).get(station, {})
        collected_time = times.get("collected", now)
        candle_time = times.get("candles", now)
        published = published_comparisons(root, station)["collected"]
        # NYC retains PR 35's fixed eligible cohort; other cities include their ledgers.
        cohort_days = sorted(
            {date.fromisoformat(r["day"]) for r in published["rows"] + published["ledger"]}
        )
        reports["collected"][station] = market_comparison.collected_comparison(
            snapshots,
            Store(output),
            cohort_days,
            collected_time,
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
            run_time=candle_time,
            start=TEST_START,
            end=TEST_END,
            exceptions=exceptions,
            station=station,
            series=series,
            distribution_loader=IntegerNormalMixture.from_dict,
        )
        print(json.dumps(dict(finalized_market_station=station)), flush=True)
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


BASE_COMMIT = "79aceda4a889b1fa50be0ed9b1a6c5b4a0c4b6c7"
FROZEN_SHA = "a67cfaa0ce8a12defc6590eb079874ffb18d78eb53b196b424a57e489ca51c7a"
UNCHANGED_PATHS = ("src/kwb/forecast", "config/neural1.json", "pyproject.toml", "uv.lock")
RESULT_FILES = ("report.json", "exploratory.json", "final-manifest.json")


def verify_unchanged_paths(repo):
    paths = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", BASE_COMMIT, "--", *UNCHANGED_PATHS],
        cwd=repo,
        text=True,
    ).splitlines()
    if not paths:
        raise ValueError("Missing protected pre-test source paths")
    for name in paths:
        expected = subprocess.check_output(["git", "show", f"{BASE_COMMIT}:{name}"], cwd=repo)
        if (repo / name).read_bytes() != expected:
            raise ValueError("Protected forecast/config/dependency bytes changed: " + name)
    extra = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "--", *UNCHANGED_PATHS],
        cwd=repo,
        text=True,
    )
    if extra:
        raise ValueError("Untracked protected source: " + extra)
    expected_python = {p for p in paths if p.endswith(".py")}
    actual_python = {str(p.relative_to(repo)) for p in (repo / "src/kwb/forecast").rglob("*.py")}
    if actual_python != expected_python:
        raise ValueError("Protected forecast source inventory changed")


def verify_recovery(root, output, repo):
    claim_path = root / "state/phase3-neural/registry/test-started.json"
    if not claim_path.exists():
        raise ValueError("Original scoring claim is missing")
    claim = json.loads(claim_path.read_bytes())
    if claim["config_commit"] != BASE_COMMIT or Path(claim["output"]).resolve() != output.resolve():
        raise ValueError("Original claim commit or output differs")
    manifest = json.loads((output / "frozen-manifest.json").read_bytes())
    if (
        manifest["config_commit"] != BASE_COMMIT
        or sha(output / "predictions.json") != FROZEN_SHA
        or manifest["files"]["predictions.json"] != FROZEN_SHA
    ):
        raise ValueError("Original frozen prediction checksum differs")
    verify_unchanged_paths(repo)
    if any((output / name).exists() for name in RESULT_FILES):
        raise ValueError("A result file already exists")
    if (output / "recovery-started.json").exists():
        raise ValueError("Recovery was already started")
    return aware_utc(datetime.fromisoformat(claim["started_at"]))


def recover(root, output, *, repo=None):
    repo = Path.cwd() if repo is None else repo
    as_of = verify_recovery(root, output, repo)
    guard = Resources(root, repo)
    guard.check(100_000_000)
    with (output / "recovery-started.json").open("x") as stream:
        json.dump(
            dict(
                original_commit=BASE_COMMIT,
                prediction_sha256=FROZEN_SHA,
                as_of=as_of.isoformat(),
                recovery_commit=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=repo, text=True
                ).strip(),
            ),
            stream,
        )
        stream.flush()
        os.fsync(stream.fileno())
    return finalize(root, output, BASE_COMMIT, as_of)


def published_comparisons(root, station):
    if station == "KNYC":
        doc = json.loads(
            (root / "state/phase3-baseline2/pr2-comparisons/comparisons.json").read_bytes()
        )
        return {"collected": doc["b_collected"], "candles": doc["c_candles"]}
    return json.loads((root / f"state/phase3-cities/comparisons/{station}.json").read_bytes())


def rehearse(root, output):
    """Use only the original Baseline 2 experiment; never open neural predictions."""
    Resources(root, Path.cwd()).check(100_000_000)
    output.mkdir(parents=True, exist_ok=False)
    predictions, label_times, market_times, expected = [], {}, {}, {}
    expected_pairs = set()
    now = datetime.now(UTC)
    for station in STATIONS:
        directory = root / (
            "state/phase3-baseline2/pr2-test"
            if station == "KNYC"
            else f"state/phase3-cities/test/{station}"
        )
        report = json.loads((directory / "report.json").read_bytes())
        label_times[station] = aware_utc(datetime.fromisoformat(report["label_as_of"]))
        expected_pairs.update((station, r["day"]) for r in report["rows"])
        expected[station] = published_comparisons(root, station)
        market_times[station] = {
            c: aware_utc(datetime.fromisoformat(r["run_time"]))
            for c, r in expected[station].items()
        }
        for row in Store(directory).get_frozen_predictions(station, now):
            d = row["distribution"]
            distribution = IntegerNormalMixture(
                (1.0,),
                (d["mean"],),
                (d["standard_deviation"],),
                d["raw_forecast"],
                d["training_count"],
            )
            predictions.append(
                {**row, "config_commit": BASE_COMMIT, "distribution": distribution.to_dict()}
            )
    atomic_json(
        output / "predictions.json", dict(config_commit=BASE_COMMIT, predictions=predictions)
    )
    atomic_json(output / "prediction-ledger.json", dict(rows=[]))
    atomic_json(
        output / "epochs.json", dict(rehearsal="Baseline 2 frozen predictions; no neural fitting")
    )
    atomic_json(
        output / "frozen-manifest.json",
        dict(
            config_commit=BASE_COMMIT, files={"predictions.json": sha(output / "predictions.json")}
        ),
    )
    (output / "predictions.json").chmod(0o444)
    report = finalize(
        root, output, BASE_COMMIT, now, label_times=label_times, market_times=market_times
    )
    comparisons = json.loads((output / "exploratory.json").read_bytes())
    failures = []
    if {(r["station"], r["day"]) for r in report["paired"]} != expected_pairs:
        failures.append(dict(kind="primary_cohort"))
    for row in report["paired"]:
        if abs(row["difference"]) > 1e-12:
            failures.append(
                dict(
                    kind="primary",
                    station=row["station"],
                    day=row["day"],
                    difference=row["difference"],
                )
            )
    for station in STATIONS:
        for cohort in ("collected", "candles"):
            actual, prior = comparisons["reports"][cohort][station], expected[station][cohort]
            if (
                actual["ledger"] != prior["ledger"]
                or actual["summary"]["days_scored"] != prior["summary"]["days_scored"]
            ):
                failures.append(dict(kind="cohort", station=station, cohort=cohort))
            arows, brows = (
                {r["day"]: r for r in actual["rows"]},
                {r["day"]: r for r in prior["rows"]},
            )
            if arows.keys() != brows.keys():
                failures.append(dict(kind="days", station=station, cohort=cohort))
            for day in arows.keys() & brows.keys():
                for metric in ("model_brier", "market_brier", "model_rps", "market_rps"):
                    if abs(arows[day][metric] - brows[day][metric]) > 1e-12:
                        failures.append(dict(kind=metric, station=station, cohort=cohort, day=day))
    manifest = json.loads((output / "final-manifest.json").read_bytes())
    expected_files = {
        "predictions.json",
        "prediction-ledger.json",
        "epochs.json",
        "report.json",
        "exploratory.json",
    }
    if not expected_files <= manifest["files"].keys():
        failures.append(dict(kind="missing_output"))
    for name, digest in manifest["files"].items():
        json.loads((output / name).read_bytes())
        if sha(output / name) != digest:
            failures.append(dict(kind="checksum", file=name))
    atomic_json(
        output / "rehearsal-proof.json",
        dict(
            passed=not failures,
            failures=failures,
            paired_station_days=len(report["paired"]),
            predictions=len(predictions),
        ),
    )
    if failures:
        raise ValueError(f"Rehearsal failed: {len(failures)} differences; see rehearsal-proof.json")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("rehearse", "recover"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "rehearse":
        rehearse(args.root, args.output)
    else:
        recover(args.root, args.output)


if __name__ == "__main__":
    main()
