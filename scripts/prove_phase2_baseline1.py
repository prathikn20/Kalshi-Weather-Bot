"""Prove Baseline 1 boundaries with temporary production faults."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MUTATIONS = [
    (
        "future-labels-real",
        "src/kwb/store.py",
        "row.station != station or row.available_at > as_of",
        "row.station != station",
        "test_changing_future_rows_never_changes_predictions_in_the_real_store",
    ),
    (
        "cache-boundary-real",
        "src/kwb/store.py",
        "r.available_at <= as_of",
        "r.available_at < as_of",
        "test_real_cached_reads_equal_plain_accessors_at_microsecond_boundaries",
    ),
    (
        "future-labels",
        "src/kwb/store.py",
        "row.station != station or row.available_at > as_of",
        "row.station != station",
        "test_changing_future_rows_never_changes_predictions_in_generated_stores",
    ),
    (
        "lead-matching",
        "src/kwb/forecast/baselines.py",
        "decision_time(label.target_date)",
        "as_of",
        "test_historical_errors_use_only_the_forecast_visible_at_the_original_decision_time",
    ),
    (
        "staleness",
        "src/kwb/forecast/baselines.py",
        "if as_of - row.available_at > timedelta(hours=12):",
        "if False:",
        "test_forecasts_older_than_twelve_hours_produce_neither_predictions_nor_training_errors",
    ),
    (
        "integer-cdf",
        "src/kwb/forecast/baselines.py",
        "k = floor(x)",
        "k = x",
        "test_the_integer_high_cdf_obeys_probability_limits_and_inclusive_interval_arithmetic",
    ),
    (
        "nonfinal-labels",
        "src/kwb/forecast/baselines.py",
        "label.label",
        "label.high_f",
        "test_nonfinal_and_unavailable_climate_highs_never_enter_the_error_set",
    ),
    (
        "cache-boundary",
        "src/kwb/store.py",
        "r.available_at <= as_of",
        "r.available_at < as_of",
        "test_cached_store_reads_equal_plain_accessors_at_and_around_availability_boundaries",
    ),
    (
        "selection-split",
        "src/kwb/eval/baseline1.py",
        "or d > VALIDATION_END",
        "or False",
        "test_candidate_selection_refuses_every_target_date_after_validation_end",
    ),
    (
        "frozen-without-label",
        "src/kwb/eval/baseline1.py",
        "        frozen.append(",
        "        if day not in labels:\n            continue\n        frozen.append(",
        "test_every_successful_test_prediction_is_frozen_even_without_a_cli_label",
    ),
    (
        "config-commit",
        "src/kwb/eval/baseline1.py",
        "if committed != config_path.read_bytes():",
        "if False:",
        "test_test_scoring_requires_the_exact_committed_selection",
    ),
    (
        "minimum-count",
        "src/kwb/forecast/baselines.py",
        " < 30:",
        " < 1:",
        "test_all_candidates_enforce_the_minimum_and_approved_window_conventions",
    ),
    (
        "silverman",
        "src/kwb/forecast/baselines.py",
        "4 / (3 * len(errors))",
        "1 / len(errors)",
        "test_all_candidates_enforce_the_minimum_and_approved_window_conventions",
    ),
    (
        "decision-time",
        "src/kwb/forecast/baselines.py",
        "if as_of != decision_time(target_date):",
        "if False:",
        "test_an_unbackfilled_decision_offset_raises",
    ),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary = []
    for name, filename, old, new, test in MUTATIONS:
        path = Path(filename)
        original = path.read_bytes()
        assert old in original.decode(), (name, old)
        command = [sys.executable, "-m", "pytest", "tests/test_baseline1.py::" + test, "-q"]
        with tempfile.TemporaryDirectory() as cache:
            env = {**os.environ, "PYTHONPYCACHEPREFIX": cache}
            try:
                path.write_text(original.decode().replace(old, new))
                failed = subprocess.run(command, capture_output=True, text=True, env=env)
                (args.output / (name + "-failure.txt")).write_text(failed.stdout + failed.stderr)
                assert failed.returncode == 1 and "FAILED" in failed.stdout, name
            finally:
                path.write_bytes(original)
            # A fresh cache cannot retain a rapidly restored same-size mutant.
            with tempfile.TemporaryDirectory() as restored_cache:
                passed = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PYTHONPYCACHEPREFIX": restored_cache},
                )
            (args.output / (name + "-restored.txt")).write_text(passed.stdout + passed.stderr)
            assert passed.returncode == 0, name
            summary.append(
                {
                    "mutation": name,
                    "test": test,
                    "failure_exit": failed.returncode,
                    "restored_exit": passed.returncode,
                }
            )
            print(name, "failed as required; restored test passed", flush=True)
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
