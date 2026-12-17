"""Validation-only selection and once-only frozen Baseline 1 test evaluation."""

import argparse
import hashlib
import json
import subprocess
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean, stdev

from kwb.eval.scoring import crps
from kwb.forecast.baselines import (
    CANDIDATES,
    Baseline1,
    Baseline1Config,
    NoPrediction,
    decision_time,
    fit,
)
from kwb.store import Store, atomic_json

VALIDATION_START = date(2021, 5, 1)
VALIDATION_END = date(2024, 10, 23)
TEST_START = date(2024, 10, 24)
TEST_END = date(2026, 12, 14)


def validate_selection_dates(days):
    if not days or any(d < VALIDATION_START or d > VALIDATION_END for d in days):
        raise ValueError("Selection targets must lie within validation and never after 2024-10-23")


def dates(start, end):
    if start > end:
        raise ValueError("Date range is reversed")
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def score_prediction(dist, observation, day):
    low, high, tail = dist.bounds(observation)
    value = crps(dist, observation, lower=low, upper=high)
    corrected = observation - dist.mean
    z = (
        corrected / dist.standard_deviation
        if dist.standard_deviation
        else (0.0 if corrected == 0 else None)
    )
    return {
        "day": str(day),
        "crps": value,
        "raw_mae": abs(observation - dist.raw_forecast),
        "raw_error": observation - dist.raw_forecast,
        "corrected_error": corrected,
        "standardized_error": z,
        "omitted_tail_error_bound": tail,
    }


def summarize(rows, ledger):
    seasons = defaultdict(list)
    undefined = Counter()
    for row in rows:
        month = date.fromisoformat(row["day"]).month
        season = ("DJF", "MAM", "JJA", "SON")[(month % 12) // 3]
        if row["standardized_error"] is None:
            undefined[season] += 1
        else:
            seasons[season].append(row["standardized_error"])
    return {
        "days_scored": len(rows),
        "excluded_by_reason": dict(Counter(r["reason"] for r in ledger)),
        "mean_crps": fmean(r["crps"] for r in rows) if rows else None,
        "raw_ndfd_mae": fmean(r["raw_mae"] for r in rows) if rows else None,
        "raw_mean_bias": fmean(r["raw_error"] for r in rows) if rows else None,
        "corrected_mean_bias": fmean(r["corrected_error"] for r in rows) if rows else None,
        "standardized_errors_by_season": {
            s: {
                "count": len(seasons[s]),
                "undefined": undefined[s],
                "sample_sd": stdev(seasons[s]) if len(seasons[s]) >= 2 else None,
            }
            for s in ("DJF", "MAM", "JJA", "SON")
        },
        "maximum_omitted_tail_error_bound": max(
            (r["omitted_tail_error_bound"] for r in rows), default=None
        ),
    }


def run_validation(forecasts, climate, days, now):
    validate_selection_dates(days)
    context = Baseline1(forecasts, climate, CANDIDATES[0])
    labels = {r.target_date: r for r in climate.get_climate_highs("KNYC", now)}
    scored = {c.name: [] for c in CANDIDATES}
    candidate_ledger = {c.name: [] for c in CANDIDATES}
    common_ledger = []
    training_ledger = {}
    for day in days:
        day_started = time.perf_counter()
        predictions = {}
        reason = None
        label = labels.get(day)
        if label is None or label.label is None:
            reason = "final CLI label unavailable"
        else:
            try:
                raw, records = context.prepare("KNYC", day, decision_time(day))
                training_ledger[str(day)] = context.last_training_ledger
                for config in CANDIDATES:
                    try:
                        predictions[config.name] = fit(raw, records, day, config)
                    except NoPrediction as error:
                        candidate_ledger[config.name].append(
                            {"day": str(day), "reason": str(error)}
                        )
                if len(predictions) != len(CANDIDATES):
                    reason = "not all candidates have 30 usable errors"
            except NoPrediction as error:
                reason = str(error)
        if reason:
            common_ledger.append({"day": str(day), "reason": reason})
            continue
        for config in CANDIDATES:
            scored[config.name].append(score_prediction(predictions[config.name], label.label, day))
        print(
            json.dumps({"day": str(day), "elapsed_seconds": time.perf_counter() - day_started}),
            flush=True,
        )
    if not all(scored[c.name] for c in CANDIDATES):
        raise ValueError("No common validation days")
    summaries = {c.name: summarize(scored[c.name], common_ledger) for c in CANDIDATES}
    selected = min(CANDIDATES, key=lambda c: summaries[c.name]["mean_crps"])
    return {
        "selected": asdict(selected),
        "candidates": summaries,
        "common_ledger": common_ledger,
        "candidate_ledgers": candidate_ledger,
        "rows": scored,
        "training_ledgers": training_ledger,
        "label_as_of": now.isoformat(),
    }


def verify_config_commit(config_path, commit):
    committed = subprocess.run(
        ["git", "show", f"{commit}:config/baseline1.json"], capture_output=True, check=True
    ).stdout
    if committed != config_path.read_bytes():
        raise ValueError("Config differs from the committed selection")
    return subprocess.run(
        ["git", "rev-parse", f"{commit}^{{commit}}"], capture_output=True, text=True, check=True
    ).stdout.strip()


def run_test(model, climate, days, now, output, config_commit, *, station="KNYC"):
    output.mkdir(parents=True, exist_ok=True)
    # An exclusive marker prohibits rescoring after observing any test result.
    with (output / "score-started.json").open("x") as stream:
        json.dump({"config_commit": config_commit, "started_at": now.isoformat()}, stream)
    frozen, rows, ledger, training_ledger = [], [], [], {}
    distributions = {}
    for day in days:
        try:
            dist = model.predict(station, day, decision_time(day))
        except NoPrediction as error:
            ledger.append({"day": str(day), "reason": str(error)})
            continue
        # Freeze before inspecting the scoring label: market outcomes need no CLI label.
        frozen.append(
            {
                "station": station,
                "day": str(day),
                "as_of": decision_time(day).isoformat(),
                "distribution": dist.to_dict(),
                "config_commit": config_commit,
            }
        )
        atomic_json(
            output / "predictions.json", {"predictions": frozen, "config_commit": config_commit}
        )
        training_ledger[str(day)] = model.last_training_ledger
        distributions[day] = dist
    labels = {r.target_date: r for r in climate.get_climate_highs(station, now)}
    for day, dist in distributions.items():
        label = labels.get(day)
        if label is None:
            ledger.append(
                {
                    "day": str(day),
                    "reason": "label not yet available"
                    if day >= date(2026, 12, 13)
                    else "missing CLI high",
                }
            )
        elif label.label is None:
            ledger.append({"day": str(day), "reason": "nonfinal or missing climate high"})
        else:
            rows.append(score_prediction(dist, label.label, day))
    report = {
        "config_commit": config_commit,
        "label_as_of": now.isoformat(),
        "frozen_predictions": len(frozen),
        "summary": summarize(rows, ledger),
        "rows": rows,
        "ledger": ledger,
        "training_ledgers": training_ledger,
    }
    atomic_json(output / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["select", "score-test", "pilot"])
    parser.add_argument("--forecast-store", required=True, type=Path)
    parser.add_argument("--climate-store", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--config", default=Path("config/baseline1.json"), type=Path)
    parser.add_argument("--config-commit")
    parser.add_argument("--start", type=date.fromisoformat, default=VALIDATION_START)
    parser.add_argument("--end", type=date.fromisoformat, default=VALIDATION_END)
    args = parser.parse_args()
    now = datetime.now(UTC)
    if args.command in {"select", "pilot"}:
        days = dates(args.start, args.end)
        validate_selection_dates(days)
    else:
        if not args.config_commit:
            parser.error("--config-commit is required for score-test")
        commit = verify_config_commit(args.config, args.config_commit)
        days = dates(TEST_START, TEST_END)
    started = time.perf_counter()
    forecasts = Store(args.forecast_store).forecast_reader("KNYC", decision_time(days[-1]))
    climate = Store(args.climate_store).climate_reader("KNYC", now)
    if args.command in {"select", "pilot"}:
        report = run_validation(forecasts, climate, days, now)
        atomic_json(args.output / "validation.json", report)
        if args.command == "select":
            validation_sha = hashlib.sha256(
                (args.output / "validation.json").read_bytes()
            ).hexdigest()
            atomic_json(
                args.config,
                {
                    "selected": report["selected"],
                    "validation_sha256": validation_sha,
                    "validation_start": str(VALIDATION_START),
                    "validation_end": str(VALIDATION_END),
                    "test_start": str(TEST_START),
                    "test_end": str(TEST_END),
                    "silverman": "sample_sd * (4/(3*n))**(1/5)",
                    "seasonal_calendar": "366-slot year 2000",
                    "zero_variance": "point mass",
                    "tie_break": "listed candidate order",
                    "standardized_errors": "continuous fitted mean and standard deviation",
                    "crps": "CDF integrator tolerance 0.001; separate Gaussian tail bound",
                },
            )
    else:
        config = Baseline1Config(**json.loads(args.config.read_text())["selected"])
        report = run_test(
            Baseline1(forecasts, climate, config), climate, days, now, args.output, commit
        )
    print(
        json.dumps(
            {
                "elapsed_seconds": time.perf_counter() - started,
                "summary": report.get("summary"),
                "selected": report.get("selected"),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
