"""Deliberately violate predeclared city-analysis properties and restore exact bytes."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    blend = "src/kwb/eval/blend.py"
    common = "src/kwb/eval/market_comparison.py"
    candles = "src/kwb/eval/candle_comparison.py"
    cities = "src/kwb/eval/cities.py"
    events = "src/kwb/collectors/city_events.py"
    ops = "src/kwb/ops/cities_candles.py"
    test = "tests/test_phase3_cities_comparison.py"
    event_test = "tests/test_phase3_city_candles.py"
    policy_test = "tests/test_city_collection_policy.py"
    policy = "src/kwb/collectors/kalshi_task_policy.py"
    cases = [
        (
            "shared-task-clock",
            policy,
            [('"rate_seconds": 1,', '"rate_seconds": 0,')],
            policy_test,
            "separate_task_raw_roots",
        ),
        (
            "first-429-pause",
            policy,
            [("timedelta(minutes=30)", "timedelta(minutes=1)")],
            policy_test,
            "first_task_429",
        ),
        (
            "second-429-stop",
            policy,
            [('len(state["responses_429"]) >= 2', 'len(state["responses_429"]) >= 3')],
            policy_test,
            "second_task_429",
        ),
        (
            "permanent-task-pacing",
            policy,
            [('state["rate_seconds"] = 2', 'state["rate_seconds"] = 1')],
            policy_test,
            "first_task_429",
        ),
        (
            "weight-time-boundary",
            blend,
            [
                (
                    'TUNE_START <= date.fromisoformat(r["day"]) <= TUNE_END',
                    'TUNE_START <= date.fromisoformat(r["day"]) <= EVAL_END',
                )
            ],
            test,
            "changing_or_adding_any_2026",
        ),
        (
            "matched-brackets",
            blend,
            [("or set(model) != set(tickers)", "or False")],
            test,
            "identical_dates_cities_and_brackets",
        ),
        (
            "probability-mass",
            blend,
            [("(1 - weight) * market[t]", "(1 + weight) * market[t]")],
            test,
            "every_blended_distribution",
        ),
        (
            "primary-difference-sign",
            blend,
            [
                (
                    'blend_minus_market=fmean(s["blend"] - s["market"] for s in scores)',
                    'blend_minus_market=fmean(s["market"] - s["blend"] for s in scores)',
                )
            ],
            test,
            "primary_test_finds_weather",
        ),
        (
            "uniform-control",
            blend,
            [('and contrasts["blend_minus_control"]["interval_95"][1] < 0', "and True")],
            test,
            "noisy_copy_of_market",
        ),
        (
            "date-weighting",
            blend,
            [
                (
                    "fmean(fmean(values) for _, values in sorted(by_date.items()))",
                    "fmean(v for values in by_date.values() for v in values)",
                )
            ],
            test,
            "independent_small_reference",
        ),
        (
            "date-bootstrap",
            common,
            [("values[(start + j) % n]", "values[start]")],
            test,
            "independent_small_reference",
        ),
        (
            "holm-monotonicity",
            blend,
            [
                (
                    "previous = max(previous, min(1.0, (len(values) - rank) * values[index]))",
                    "previous = min(1.0, (len(values) - rank) * values[index])",
                )
            ],
            test,
            "hand_worked_example",
        ),
        (
            "two-sided-p",
            blend,
            [
                (
                    "sum(abs(m - mu) >= abs(mu) for m in means)",
                    "sum(abs(m - mu) > abs(mu) for m in means)",
                )
            ],
            test,
            "identical_forecasts_choose_zero",
        ),
        (
            "negative-direction-p",
            blend,
            [("sum(m - mu <= mu for m in means)", "sum(m - mu >= mu for m in means)")],
            test,
            "independent_small_reference",
        ),
        (
            "zero-weight-verdict",
            blend,
            [("if model_weight == 0", "if False")],
            test,
            "identical_forecasts_choose_zero",
        ),
        (
            "three-city-minimum",
            blend,
            [("if len(rows) < min_cities:", "if len(rows) < 1:")],
            test,
            "primary_evaluation_needs_three",
        ),
        (
            "percentage-interval",
            blend,
            [("100 * v / market_mean", "v / market_mean")],
            test,
            "primary_evaluation_needs_three",
        ),
        (
            "nyc-primary-exclusion",
            blend,
            [('if not descriptive and any(r["station"] == "KNYC" for r in panel):', "if False:")],
            test,
            "nyc_never_enters",
        ),
        (
            "gate-a-blocks",
            candles,
            [('if not gate_a["passed"] or not gate_b["passed"]:', 'if not gate_b["passed"]:')],
            test,
            "failed_city_gate",
        ),
        (
            "gate-b-blocks",
            candles,
            [('if not gate_a["passed"] or not gate_b["passed"]:', 'if not gate_a["passed"]:')],
            test,
            "failed_city_gate",
        ),
        (
            "one-city-one-look",
            cities,
            [('with path.open("x") as stream:', 'with path.open("w") as stream:')],
            test,
            "second_test_scoring",
        ),
        (
            "one-analysis-commit",
            cities,
            [('if json.loads(analysis.read_bytes())["analysis_commit"] != commit:', "if False:")],
            test,
            "second_test_scoring",
        ),
        (
            "freeze-before-labels",
            "src/kwb/eval/baseline1.py",
            [
                (
                    "    labels = {r.target_date: r for r in "
                    "climate.get_climate_highs(station, now)}\n",
                    "",
                ),
                (
                    "    frozen, rows, ledger, training_ledger = [], [], [], {}",
                    "    labels = {r.target_date: r for r in "
                    "climate.get_climate_highs(station, now)}\n"
                    "    frozen, rows, ledger, training_ledger = [], [], [], {}",
                ),
            ],
            test,
            "persisted_before_any_scoring_label",
        ),
        (
            "frozen-recipe",
            cities,
            [
                (
                    "def fixed_models(root, station, horizon, now):\n"
                    '    if sha(Path("config/baseline2.json")) != RECIPE_SHA256:',
                    "def fixed_models(root, station, horizon, now):\n    if False:",
                )
            ],
            test,
            "own_station_history",
        ),
        (
            "own-station-history",
            cities,
            [("forecast_reader(station, horizon)", 'forecast_reader("KNYC", horizon)')],
            test,
            "own_station_history",
        ),
        (
            "quote-only-reference",
            common,
            [
                (
                    "    rows, ledger = [], []\n    for day, _prediction",
                    "    rows, ledger = [], []\n    fair_values(None, [])\n"
                    "    for day, _prediction",
                )
            ],
            test,
            "quote_only_gate_references",
        ),
        (
            "collected-station-argument",
            common,
            [
                (
                    "predictions.get_frozen_predictions(station, now)",
                    'predictions.get_frozen_predictions("KNYC", now)',
                )
            ],
            test,
            "thread_the_requested_city",
        ),
        (
            "candle-series-argument",
            candles,
            [
                (
                    "snapshot_store.get_settlements(series, run_time)",
                    'snapshot_store.get_settlements("KXHIGHNY", run_time)',
                )
            ],
            test,
            "thread_the_requested_city",
        ),
        (
            "event-aggregate-cap",
            events,
            [("begin + 799 * 60", "begin + 4999 * 60")],
            event_test,
            "event_windows",
        ),
        (
            "event-complete-coverage",
            ops,
            [("if spec is not None:", "if False:")],
            event_test,
            "event_acquisition_fills_truncated",
        ),
        (
            "event-price-parity",
            events,
            [('        "yes_bid_dollars",\n', "")],
            event_test,
            "event_parity_checks_quote",
        ),
        (
            "event-source-partition",
            "src/kwb/store.py",
            [('"/" + source_partition if source_partition is not None else ""', '""')],
            event_test,
            "event_source_partitions",
        ),
        (
            "incomplete-body-resume",
            "src/kwb/ops/cities_candle_raw.py",
            [
                (
                    "except (TimeoutError, OSError, IncompleteRead) as error:",
                    "except (TimeoutError, OSError) as error:",
                )
            ],
            policy_test,
            "incomplete_http_body",
        ),
        (
            "legacy-nyc-results",
            common,
            [
                (
                    "def bootstrap_difference(values, *, resamples=10000, "
                    "seed=20261215, block_length=7):",
                    "def bootstrap_difference(values, *, resamples=10000, "
                    "seed=20261216, block_length=7):",
                )
            ],
            test,
            "generalized_comparisons_reproduce",
        ),
    ]
    cases += [
        (
            "secondary-conjunction",
            blend,
            [("    raw = [\n        max(", "    raw = [\n        min(")],
            test,
            "secondary_weather_claims_require_both",
        ),
        (
            "secondary-holm-claim",
            blend,
            [("and corrected <= 0.05,", "and corrected <= 0.5,")],
            test,
            "secondary_weather_claims_require_both",
        ),
    ]
    cases += [
        (
            "real-event-market-alignment",
            "src/kwb/parse/kalshi_candles.py",
            [
                (
                    "response.market_tickers, response.market_candlesticks, strict=True",
                    "response.market_tickers, reversed(response.market_candlesticks), strict=True",
                )
            ],
            event_test,
            "real_event_pilot_responses",
        ),
    ]
    summary = []
    for index, (name, filename, replacements, test_file, selection) in enumerate(cases):
        path = Path(filename)
        original, stat = path.read_bytes(), path.stat()
        modified = original.decode()
        for before, after in replacements:
            if modified.count(before) != 1:
                raise ValueError(f"{name}: mutation target must be unique: {before}")
            modified = modified.replace(before, after)
        command = [sys.executable, "-m", "pytest", test_file, "-q", "-k", selection]
        try:
            path.write_text(modified)
            stamp = time.time() + 10 + index * 4
            os.utime(path, (stamp, stamp))
            broken = subprocess.run(command, capture_output=True, text=True)
            (args.output / (name + "-broken.txt")).write_text(
                f"exit={broken.returncode}\n" + broken.stdout + broken.stderr
            )
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        if broken.returncode != 1 or "FAILED" not in broken.stdout:
            raise RuntimeError(name + " did not produce the required test failure")
        restored = subprocess.run(command, capture_output=True, text=True)
        (args.output / (name + "-restored.txt")).write_text(
            f"exit={restored.returncode}\n" + restored.stdout + restored.stderr
        )
        if restored.returncode:
            raise RuntimeError(name + " failed after restoration")
        summary.append(dict(name=name, file=filename, test=selection, broken=1, restored=0))
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(name, "failed 1, restored 0", flush=True)


if __name__ == "__main__":
    main()
