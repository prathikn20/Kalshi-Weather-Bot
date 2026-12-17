"""Offline neural validation, immutable experiment claim and one test look."""

import argparse
import json
import os
import shutil
import subprocess
import time
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import fmean

from kwb.eval.baseline1 import (
    VALIDATION_END,
    VALIDATION_START,
    dates,
    score_prediction,
    validate_selection_dates,
)
from kwb.forecast.baseline2 import Baseline2, Baseline2Config
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.forecast.neural.config import CANDIDATES, STATIONS
from kwb.forecast.neural.features import NeuralFeatures
from kwb.forecast.neural.model import NeuralForecaster
from kwb.store import Store, atomic_json


class Resources:
    def __init__(self, root, worktree):
        self.root, self.worktree = root, worktree
        self.baseline = json.loads((root / "state/phase3-neural/disk-baseline.json").read_bytes())

    def check(self, reserve=0):
        current = {}
        transient_disappearances = []
        for path in self.baseline:
            measurement = subprocess.run(["du", "-sk", path], capture_output=True, text=True)
            if measurement.returncode:
                errors = measurement.stderr.splitlines()
                if not errors or any("No such file or directory" not in e for e in errors):
                    raise RuntimeError("Disk measurement failed: " + measurement.stderr)
                # Compaction tests remove their own temporary members while du walks.
                # Preserve this measurement oddity explicitly; absent files occupy no disk.
                transient_disappearances.extend(errors)
            current[path] = int(measurement.stdout.split()[0]) * 1024
        growth = sum(current[p] - v for p, v in self.baseline.items())
        free = shutil.disk_usage(self.root).free
        if growth + reserve > 4_000_000_000 or free - reserve < 10_000_000_000:
            raise RuntimeError(f"STOP: disk guard: growth={growth}, free={free}, reserve={reserve}")
        return dict(growth=growth, free=free, transient_disappearances=transient_disappearances)


def setup(root, horizon):
    nbm, forecasts, climate = {}, {}, {}
    for station in STATIONS:
        nbm[station] = Store(root / "data/nbm_text").nbm_text_reader(station, horizon)
        forecasts[station] = Store(root / "data/nws_forecasts").forecast_reader(station, horizon)
        climate[station] = Store(root / "data/climate").climate_reader(station, horizon)
    return NeuralFeatures(nbm, forecasts, climate, horizon), nbm, forecasts, climate


def date_mean(rows, minimum=4):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["day"]].append(row)
    daily = []
    for day, values in sorted(grouped.items()):
        if len({r["station"] for r in values}) != len(values):
            raise ValueError("Duplicate station day")
        if len(values) >= minimum:
            daily.append(
                dict(
                    day=day,
                    stations=[r["station"] for r in values],
                    crps=fmean(r["crps"] for r in values),
                )
            )
    if not daily:
        raise ValueError("No dates meet minimum station count")
    return dict(
        mean_crps=fmean(r["crps"] for r in daily),
        daily=daily,
        station_days=sum(len(r["stations"]) for r in daily),
    )


def claim_test(root, output, commit):
    registry = root / "state/phase3-neural/registry"
    registry.mkdir(parents=True, exist_ok=True)
    with (registry / "test-started.json").open("x") as stream:
        json.dump(
            dict(
                output=str(output.resolve()),
                config_commit=commit,
                started_at=datetime.now(UTC).isoformat(),
            ),
            stream,
        )
        stream.flush()
        os.fsync(stream.fileno())


def verify_config(path, commit):
    committed = subprocess.check_output(["git", "show", f"{commit}:config/neural1.json"])
    if path.read_bytes() != committed:
        raise ValueError("Neural config differs from committed bytes")
    subprocess.run(
        [
            "git",
            "diff",
            "--exit-code",
            commit,
            "--",
            "src/kwb",
            "config/neural1.json",
            "pyproject.toml",
            "uv.lock",
        ],
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "rev-parse", f"{commit}^{{commit}}"], text=True).strip()


def pilot(root, output, workers):
    from kwb.forecast.neural.training import fit_ensemble

    guard = Resources(root, Path.cwd())
    guard.check(50_000_000)
    features, *_ = setup(root, decision_time(VALIDATION_END))
    results = []
    for quarter in (date(2021, 4, 1), date(2024, 10, 1)):
        for config in CANDIDATES:
            rows = features.training_rows(
                quarter, decision_time(quarter), feature_set=config.feature_set
            )
            start = time.perf_counter()
            fits = fit_ensemble(
                rows, replace(config, seeds=config.seeds[:workers]), workers=workers
            )
            seconds = time.perf_counter() - start
            results.append(
                dict(
                    quarter=str(quarter),
                    candidate=config.name,
                    rows=len(rows),
                    seconds=seconds,
                    seeds=len(fits),
                    epochs=[
                        dict(
                            best_epoch=f["best_epoch"],
                            stage1_epochs=f["stage1_epochs"],
                            stage2_epochs=f["stage2_epochs"],
                            hit_limit=f["hit_limit"],
                        )
                        for f in fits
                    ],
                )
            )
            atomic_json(output / "pilot.json", dict(results=results, resources=guard.check()))
            print(json.dumps(results[-1]), flush=True)
    # Latest-size fits for ALL 15 quarters is a conservative timing projection.
    latest = [r for r in results if r["quarter"] == "2024-10-01"]
    projection = sum(r["seconds"] * 5 / r["seeds"] for r in latest) * 15
    atomic_json(
        output / "pilot.json",
        dict(
            results=results,
            projected_validation_seconds=projection,
            workers=workers,
            resources=guard.check(),
        ),
    )
    if projection > 8 * 3600:
        raise RuntimeError(
            f"STOP: projected validation {projection / 3600:.2f} hours exceeds eight"
        )


def run_validation(root, output, workers, days=None):
    days = dates(VALIDATION_START, VALIDATION_END) if days is None else days
    validate_selection_dates(days)
    if days != dates(VALIDATION_START, VALIDATION_END):
        raise ValueError("Selection requires complete validation interval")
    guard = Resources(root, Path.cwd())
    features, nbm, forecasts, climate = setup(root, decision_time(VALIDATION_END))
    now = datetime.now(UTC)
    labels = {
        s: {r.target_date: r for r in Store(root / "data/climate").get_climate_highs(s, now)}
        for s in STATIONS
    }
    recipe = Baseline2Config.from_dict(
        json.loads(Path("config/baseline2.json").read_bytes())["selected"]
    )
    baseline = {s: Baseline2(nbm[s], forecasts[s], climate[s], recipe) for s in STATIONS}
    all_rows = {}
    ledgers = {}
    epochs = {}

    def run(config, name):
        rows, ledger = [], []
        epochs[name] = {}

        def fitted(quarter, fits, training_ledger):
            guard.check(5_000_000)
            with (root / "state/phase3-neural/progress.md").open("a") as log:
                log.write(
                    f"\nCompleted {name} quarterly two-stage refit {quarter}; "
                    f"best epochs: {[f['best_epoch'] for f in fits]}; "
                    f"limit flags: {[f['hit_limit'] for f in fits]}.\n"
                )
            epochs[name][str(quarter)] = [
                {k: v for k, v in f.items() if k != "state"} for f in fits
            ]
            atomic_json(output / "epochs.json", epochs)
            atomic_json(
                output / "fits" / name / f"{quarter}.json",
                dict(config=config.to_dict(), fits=fits, training_ledger=training_ledger),
            )

        model = NeuralForecaster(features, config, workers=workers, on_fit=fitted)
        for day in days:
            for station in STATIONS:
                try:
                    dist = model.predict(station, day, decision_time(day))
                    label = labels[station].get(day)
                    if label is None or label.label is None:
                        raise NoPrediction("final CLI label unavailable")
                    rows.append(dict(station=station, **score_prediction(dist, label.label, day)))
                except NoPrediction as error:
                    ledger.append(dict(station=station, day=str(day), reason=str(error)))
        all_rows[name], ledgers[name] = rows, ledger
        atomic_json(
            output / f"{name}.json", dict(config=config.to_dict(), rows=rows, ledger=ledger)
        )

    for config in CANDIDATES:
        start = time.perf_counter()
        run(config, config.name)
        print(
            json.dumps(dict(candidate=config.name, seconds=time.perf_counter() - start)), flush=True
        )
    rows, ledger = [], []
    for day in days:
        for station in STATIONS:
            label = labels[station].get(day)
            if label is None or label.label is None:
                ledger.append(
                    dict(station=station, day=str(day), reason="final CLI label unavailable")
                )
                continue
            try:
                rows.append(
                    dict(
                        station=station,
                        **score_prediction(
                            baseline[station].predict(station, day, decision_time(day)),
                            label.label,
                            day,
                        ),
                    )
                )
            except NoPrediction as error:
                ledger.append(dict(station=station, day=str(day), reason=str(error)))
    all_rows["baseline2"], ledgers["baseline2"] = rows, ledger
    identities = [{(r["day"], r["station"]) for r in rows} for rows in all_rows.values()]
    common = set.intersection(*identities)
    summaries = {
        name: date_mean([r for r in rows if (r["day"], r["station"]) in common])
        for name, rows in all_rows.items()
    }
    selected = min(CANDIDATES, key=lambda c: summaries[c.name]["mean_crps"])
    ablations = [
        ("without-embedding", replace(selected, station_embedding=False)),
        ("one-seed", replace(selected, seeds=selected.seeds[:1])),
    ]
    if selected.feature_set == "L":
        ablations.append(("without-rolling-errors", replace(selected, rolling_errors=False)))
    for name, config in ablations:
        run(config, name)
    ablation_common = common.intersection(
        *[{(r["day"], r["station"]) for r in all_rows[name]} for name, _ in ablations]
    )
    ablation_scores = {
        name: date_mean([r for r in all_rows[name] if (r["day"], r["station"]) in ablation_common])
        for name in [selected.name, *[n for n, _ in ablations]]
    }
    report = dict(
        selected=selected.to_dict(),
        candidates=summaries,
        ablations=ablation_scores,
        beats_baseline2=summaries[selected.name]["mean_crps"] < summaries["baseline2"]["mean_crps"],
        common_station_days=len(common),
        label_as_of=now.isoformat(),
        ledgers=ledgers,
        rows=all_rows,
        epochs=epochs,
        resources=guard.check(),
    )
    atomic_json(output / "validation.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("pilot", "select", "score-test", "report"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--config", type=Path, default=Path("config/neural1.json"))
    parser.add_argument("--config-commit")
    args = parser.parse_args()
    if args.command == "pilot":
        pilot(args.root, args.output, args.workers)
    elif args.command == "select":
        run_validation(args.root, args.output, args.workers)
    elif args.command == "score-test":
        if not args.config_commit:
            parser.error("--config-commit is required")
        from kwb.eval.neural_test import score_test_once

        score_test_once(args.root, args.output, args.config, args.config_commit, args.workers)
    else:
        print((args.output / "report.json").read_text())


if __name__ == "__main__":
    main()
