"""Break required Baseline 2 properties, capture the failure, and restore exactly."""

import argparse
import os
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    model = Path("src/kwb/forecast/baseline2.py")
    evaluation = Path("src/kwb/eval/baseline2.py")
    comparison = Path("src/kwb/eval/baseline2_comparison.py")
    market = Path("src/kwb/eval/market_comparison.py")
    candles = Path("src/kwb/eval/candle_comparison.py")
    shared = Path("src/kwb/eval/baseline1.py")
    files = ["tests/test_phase3_baseline2.py", "tests/test_phase3_baseline2_comparison.py"]
    future = [
        ("r.available_at <= as_of", "True"),
        ("if row.available_at <= as_of:", "if True:"),
        (
            "label.available_at > as_of or not self.config.contains(day, target_date)",
            "not self.config.contains(day, target_date)",
        ),
    ]
    cases = [
        (
            "future-generated",
            model,
            future,
            "future_rows_cannot_change_baseline_two_predictions_in_generated",
        ),
        (
            "future-real",
            model,
            future,
            "future_rows_cannot_change_baseline_two_predictions_on_real",
        ),
        (
            "historical-cycle",
            model,
            [
                (
                    "cutoff = decision_time(day)",
                    "cutoff = decision_time(day) + timedelta(days=10000)",
                )
            ],
            "historical_training_inputs",
        ),
        (
            "target-fallback",
            model,
            [
                (
                    "current = self.features(target_date, nbp, nbs, ndfd)",
                    "if not nbp.get(target_date):\n"
                    "            return IntegerNormalHigh(65, 2, 65, 0)\n"
                    "        current = self.features(target_date, nbp, nbs, ndfd)",
                )
            ],
            "missing_required_target_inputs",
        ),
        (
            "training-feature",
            model,
            [('if names & {"txn", "overnight_max", "excess"}:', "if True:")],
            "missing_training_feature",
        ),
        (
            "prediction-order",
            model,
            [
                (
                    "current = self.features(target_date, nbp, nbs, ndfd)",
                    "current = self.features(target_date, nbp, nbs, ndfd)\n"
                    '        self._order = getattr(self, "_order", 0) + 1\n'
                    '        current["txnmn"] = current.get("txnmn", 0) + self._order',
                )
            ],
            "fitting_is_identical",
        ),
        (
            "gaussian-crps",
            model,
            [
                (
                    "return sd * (z * (2 * cdf - 1) + 2 * phi - 1 / sqrt(pi))",
                    "return sd * (z * (2 * cdf - 1) + 2 * phi)",
                )
            ],
            "crps_matches_independent",
        ),
        (
            "analytic-gradient",
            model,
            [("grad_mu = 1 - 2 * cdf", "grad_mu = 2 * cdf - 1")],
            "analytic_crps_gradients",
        ),
        (
            "objective-start",
            model,
            [("if value > initial_objective + 1e-10:", "if False:")],
            "optimizer_result_worse",
        ),
        (
            "recover-mean",
            model,
            [
                (
                    "intercept = result.x[0] - float(slopes @ centers)",
                    "intercept = result.x[0] + 10 - float(slopes @ centers)",
                )
            ],
            "recovers_known",
        ),
        ("recover-spread", model, [("*result.x[-2:]", "*(result.x[-2:] + 0.5)")], "recovers_known"),
        (
            "integer-cdf",
            model,
            [("threshold = floor(x) + 0.5", "threshold = x + 0.5")],
            "cdfs_obey_the_distribution",
        ),
        (
            "selection-boundary",
            evaluation,
            [("    validate_selection_dates(days)\n    models =", "    models =")],
            "selection_refuses_every_target",
        ),
        (
            "zero-excess",
            model,
            [
                (
                    'initial[1 + feature_names.index("excess")] = 0.0',
                    'initial[1 + feature_names.index("excess")] = 0.25',
                )
            ],
            "all_zero_excess",
        ),
        (
            "raw-spread-floor",
            model,
            [('float(max(current["txnsd"], 1))', 'float(current["txnsd"])')],
            "raw_nbp_uses",
        ),
        (
            "sample-spread",
            model,
            [("stdev(errors)", "stdev(errors) * sqrt((len(errors) - 1) / len(errors))")],
            "error_candidates_fit_the_sample",
        ),
        (
            "minimum-errors",
            model,
            [("if len(training) < 30:", "if len(training) < 1:")],
            "thirteen_candidates",
        ),
        (
            "minimum-emos",
            model,
            [("if len(rows) < 180:", "if len(rows) < 30:")],
            "thirteen_candidates",
        ),
        (
            "config-commit",
            evaluation,
            [("if path.read_bytes() != committed:", "if False:")],
            "test_scoring_requires_the_exact",
        ),
        (
            "market-loader",
            market,
            [
                (
                    'distribution_loader(prediction["distribution"])',
                    'FittedHigh.from_dict(prediction["distribution"])',
                )
            ],
            "both_existing_comparison_loops",
        ),
        (
            "candle-loader",
            candles,
            [
                (
                    'distribution_loader(frozen[str(day)]["distribution"])',
                    'FittedHigh.from_dict(frozen[str(day)]["distribution"])',
                )
            ],
            "both_existing_comparison_loops",
        ),
        (
            "model-verdict",
            comparison,
            [("interval[1] < 0", "interval[1] > 0")],
            "name_the_correct_baseline",
        ),
        (
            "freeze-without-label",
            shared,
            [
                (
                    "        frozen.append(",
                    (
                        "        if labels.get(day) is None:\n"
                        "            continue\n        frozen.append("
                    ),
                )
            ],
            "predictions_are_frozen_without_labels",
        ),
        (
            "one-test-run",
            shared,
            [
                (
                    '(output / "score-started.json").open("x")',
                    '(output / "score-started.json").open("w")',
                )
            ],
            "predictions_are_frozen_without_labels",
        ),
    ]
    cases.extend(
        [
            (
                "full-validation",
                evaluation,
                [
                    (
                        (
                            'if args.command == "select" and days != '
                            "dates(VALIDATION_START, VALIDATION_END):"
                        ),
                        "if False:",
                    )
                ],
                "partial_validation_intervals",
            ),
            (
                "pilot-stop",
                evaluation,
                [
                    (
                        'if args.command == "select" and report["baseline1_beats_all_candidates"]:',
                        'if report["baseline1_beats_all_candidates"]:',
                    )
                ],
                "only_full_validation_selection_stops",
            ),
        ]
    )
    cases.append(
        (
            "common-frozen-crps",
            comparison,
            [
                ("if day not in old_scores:", "if False:"),
                (
                    "old = old_scores[day]",
                    "old = old_scores.get(day, next(iter(old_scores.values())))",
                ),
            ],
            "reports_keep_collected",
        )
    )
    env = {
        **os.environ,
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
    }
    for name, path, edits, test in cases:
        original = path.read_text()
        mutated = original
        for before, after in edits:
            if mutated.count(before) != 1:
                raise ValueError(f"{name}: expected one mutation target {before!r}")
            mutated = mutated.replace(before, after)
        command = ["uv", "run", "--locked", "--group", "ndfd", "pytest", *files, "-q", "-k", test]
        try:
            path.write_text(mutated)
            for cache in Path("src/kwb").rglob("*.pyc"):
                cache.unlink()
            broken = subprocess.run(command, env=env, capture_output=True, text=True)
            (args.output / (name + "-broken.txt")).write_text(
                f"exit={broken.returncode}\n" + broken.stdout + broken.stderr
            )
            if broken.returncode != 1 or "FAILED" not in broken.stdout:
                raise RuntimeError(f"{name}: test did not demonstrate a behavioral failure")
        finally:
            path.write_text(original)
        for cache in Path("src/kwb").rglob("*.pyc"):
            cache.unlink()
        restored = subprocess.run(command, env=env, capture_output=True, text=True)
        (args.output / (name + "-restored.txt")).write_text(
            f"exit={restored.returncode}\n" + restored.stdout + restored.stderr
        )
        if restored.returncode:
            raise RuntimeError(f"{name}: restored test did not pass")
        print(name, "failed 1, restored 0", flush=True)


if __name__ == "__main__":
    main()
