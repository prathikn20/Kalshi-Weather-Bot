"""Validation-only selection, committed config gate, and one frozen test run."""

import argparse
import hashlib
import json
import subprocess
import time
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import fmean

from kwb.eval.baseline1 import (
    TEST_END,
    TEST_START,
    VALIDATION_END,
    VALIDATION_START,
    dates,
    run_test,
    score_prediction,
    summarize,
    validate_selection_dates,
)
from kwb.forecast.baseline2 import CANDIDATES, Baseline2, Baseline2Config, nbm_row
from kwb.forecast.baselines import Baseline1, Baseline1Config, NoPrediction, decision_time
from kwb.store import Store, atomic_json


def run_validation(nbm, forecasts, climate, days, now, baseline1_config):
    validate_selection_dates(days)
    models = {c.name: Baseline2(nbm, forecasts, climate, c) for c in CANDIDATES}
    models["baseline1"] = Baseline1(forecasts, climate, baseline1_config)
    labels = {
        r.target_date: r
        for r in climate.get_climate_highs("KNYC", now)
        if VALIDATION_START <= r.target_date <= VALIDATION_END
    }
    scores = {name: [] for name in models}
    ledgers = {name: [] for name in models}
    histories = {name: {} for name in models}
    common_ledger = []
    zero_counts = Counter()
    for day in days:
        started = time.perf_counter()
        distributions = {}
        for name, model in models.items():
            try:
                distributions[name] = model.predict("KNYC", day, decision_time(day))
            except NoPrediction as error:
                ledgers[name].append({"day": str(day), "reason": str(error)})
            histories[name][str(day)] = model.last_training_ledger
            if getattr(model, "last_all_zero_excess", False):
                zero_counts[name] += 1
        label = labels.get(day)
        if label is None or label.label is None:
            common_ledger.append({"day": str(day), "reason": "final CLI label unavailable"})
            continue
        if len(distributions) != len(models):
            common_ledger.append(
                {"day": str(day), "reason": "not every candidate and Baseline 1 predicts"}
            )
            continue
        nbs = nbm_row(
            nbm.get_nbs_forecasts("KNYC", decision_time(day)), day, decision_time(day), "NBS"
        )
        excess = max(0, max(nbs.tmp_06, nbs.tmp_09, nbs.tmp_12) - nbs.txn)
        for name, dist in distributions.items():
            scores[name].append(
                {
                    **score_prediction(dist, label.label, day),
                    "excess_positive": excess > 0,
                    "center_mae": abs(label.label - dist.mean),
                }
            )
        print(json.dumps({"day": str(day), "seconds": time.perf_counter() - started}), flush=True)
    if not scores["baseline1"]:
        raise ValueError("No common validation days")
    summaries = {
        name: {
            **summarize(rows, common_ledger),
            "center_mae": fmean(r["center_mae"] for r in rows),
            "all_zero_excess_fits": zero_counts[name],
        }
        for name, rows in scores.items()
    }
    selected = min(CANDIDATES, key=lambda c: summaries[c.name]["mean_crps"])
    baseline1_wins = summaries["baseline1"]["mean_crps"] < summaries[selected.name]["mean_crps"]
    return dict(
        selected=selected.to_dict(),
        baseline1_beats_all_candidates=baseline1_wins,
        candidates=summaries,
        rows=scores,
        candidate_ledgers=ledgers,
        common_ledger=common_ledger,
        training_ledgers=histories,
        label_as_of=now.isoformat(),
        emos_by_excess={
            c.name: {
                str(flag): {
                    "count": len(
                        group := [r for r in scores[c.name] if r["excess_positive"] == flag]
                    ),
                    "mean_crps": fmean(r["crps"] for r in group) if group else None,
                }
                for flag in (False, True)
            }
            for c in CANDIDATES
            if c.family == "emos"
        },
    )


def verify_config_commit(path, commit):
    committed = subprocess.run(
        ["git", "show", f"{commit}:config/baseline2.json"], capture_output=True, check=True
    ).stdout
    if path.read_bytes() != committed:
        raise ValueError("Config differs from committed Baseline 2 selection")
    subprocess.run(
        ["git", "diff", "--exit-code", commit, "--", "src/kwb", "config/baseline2.json"],
        capture_output=True,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", f"{commit}^{{commit}}"], capture_output=True, text=True, check=True
    ).stdout.strip()


def score_test(model, climate, days, now, output, commit, *, station="KNYC"):
    if days != dates(TEST_START, TEST_END):
        raise ValueError("Test scoring requires the entire fixed test interval")
    report = run_test(model, climate, days, now, output, commit, station=station)
    labels = {str(r.target_date): r for r in climate.get_climate_highs(station, now)}
    for row in report["rows"]:
        row["observation"] = labels[row["day"]].label
    report["summary"]["center_mae"] = (
        fmean(abs(r["corrected_error"]) for r in report["rows"]) if report["rows"] else None
    )
    report["summary"]["raw_center_mae"] = report["summary"].pop("raw_ndfd_mae")
    atomic_json(output / "report.json", report)
    files = {
        name: hashlib.sha256((output / name).read_bytes()).hexdigest()
        for name in ("predictions.json", "report.json", "score-started.json")
    }
    atomic_json(output / "frozen-manifest.json", dict(config_commit=commit, files=files))
    for name in (*files, "frozen-manifest.json"):
        (output / name).chmod(0o444)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("pilot", "select", "score-test"))
    for name in ("nbm-store", "forecast-store", "climate-store", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/baseline2.json"))
    parser.add_argument("--baseline1-config", type=Path, default=Path("config/baseline1.json"))
    parser.add_argument("--config-commit")
    parser.add_argument("--start", type=date.fromisoformat, default=VALIDATION_START)
    parser.add_argument("--end", type=date.fromisoformat, default=VALIDATION_END)
    args = parser.parse_args()
    now = datetime.now(UTC)
    if args.command == "score-test":
        if not args.config_commit:
            parser.error("--config-commit is required")
        commit = verify_config_commit(args.config, args.config_commit)
        days = dates(TEST_START, TEST_END)
    else:
        days = dates(args.start, args.end)
        validate_selection_dates(days)
        if args.command == "select" and days != dates(VALIDATION_START, VALIDATION_END):
            raise ValueError("Selection requires the entire fixed validation interval")
    horizon = decision_time(days[-1])
    nbm = Store(args.nbm_store).nbm_text_reader("KNYC", horizon)
    forecasts = Store(args.forecast_store).forecast_reader("KNYC", horizon)
    climate = Store(args.climate_store).climate_reader("KNYC", now)
    if args.command == "score-test":
        selected = Baseline2Config.from_dict(json.loads(args.config.read_bytes())["selected"])
        report = score_test(
            Baseline2(nbm, forecasts, climate, selected), climate, days, now, args.output, commit
        )
    else:
        b1 = Baseline1Config(**json.loads(args.baseline1_config.read_bytes())["selected"])
        report = run_validation(nbm, forecasts, climate, days, now, b1)
        atomic_json(args.output / "validation.json", report)
        if args.command == "select" and report["baseline1_beats_all_candidates"]:
            raise RuntimeError(
                "STOP: Baseline 1 has lower validation CRPS than all thirteen candidates"
            )
        # Config creation is explicit and occurs only after checks, proofs and replay.
        if args.command == "select":
            atomic_json(
                args.config,
                dict(
                    selected=report["selected"],
                    validation_sha256=hashlib.sha256(
                        (args.output / "validation.json").read_bytes()
                    ).hexdigest(),
                    validation_start=str(VALIDATION_START),
                    validation_end=str(VALIDATION_END),
                    test_start=str(TEST_START),
                    test_end=str(TEST_END),
                    minimum_errors=30,
                    minimum_emos_training_days=180,
                    optimizer={
                        "method": "L-BFGS-B",
                        "analytic_gradient": True,
                        "ftol": 1e-12,
                        "gtol": 1e-7,
                        "maxiter": 2000,
                        "maxls": 50,
                    },
                    initialization="minimum-norm least squares; residual sample SD; d=0",
                    objective="mean continuous Gaussian CRPS",
                    selection=(
                        "existing integer-CDF CRPS integrator; common days; listed-order ties"
                    ),
                    integer_cdf="G(floor(x)+0.5)",
                    zero_excess="coefficient zero; no exclusion",
                ),
            )
    print(json.dumps({"summary": report.get("summary"), "selected": report.get("selected")}))


if __name__ == "__main__":
    main()
