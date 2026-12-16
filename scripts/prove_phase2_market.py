"""Prove pure pricing and paired market comparison boundaries."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MUTATIONS = [
    (
        "cdf-tail-limits",
        "src/kwb/pricing.py",
        "left_tail, right_tail = dist.cdf(-inf), dist.cdf(inf)",
        "left_tail, right_tail = 0.0, 1.0",
        "tests/test_pricing.py::test_invalid_cdf_limits_raise_instead_of_inventing_tail_mass",
    ),
    (
        "observed-cutoff",
        "src/kwb/store.py",
        "WHERE series_ticker = ? AND available_at <= ? ORDER BY target_date",
        "WHERE series_ticker = ? AND available_at >= ? ORDER BY target_date",
        "tests/test_market_comparison.py::"
        "test_observed_target_dates_match_visible_history_at_microsecond_boundaries",
    ),
    (
        "partition",
        "src/kwb/pricing.py",
        "left.upper + 1 != right.lower",
        "False",
        "tests/test_pricing.py::test_gaps_overlaps_duplicate_tickers_and_missing_tails_raise[gap]",
    ),
    (
        "tails",
        "src/kwb/pricing.py",
        "if ordered[0].lower is not None or ordered[-1].upper is not None:",
        "if False:",
        "tests/test_pricing.py::test_gaps_overlaps_duplicate_tickers_and_missing_tails_raise[lower_tail]",
    ),
    (
        "model-normalization",
        "src/kwb/pricing.py",
        "    if abs(fsum(probabilities.values()) - 1)",
        (
            "    probabilities = {t:p/fsum(probabilities.values()) "
            "for t,p in probabilities.items()}\n"
            "    if abs(fsum(probabilities.values()) - 1)"
        ),
        "tests/test_pricing.py::test_fair_values_are_pure_and_cover_every_integer_once_without_normalizing",
    ),
    (
        "strict-tail",
        "src/kwb/pricing.py",
        "lower += 1",
        "lower += 0",
        "tests/test_pricing.py::test_strict_temperature_tails_convert_to_inclusive_integer_bounds",
    ),
    (
        "future-quote",
        "src/kwb/eval/market_comparison.py",
        "if quote.available_at > as_of or quote.quote_at > as_of:",
        "if False:",
        "tests/test_market_comparison.py::test_model_and_market_scores_use_identical_days_brackets_and_decision_cutoffs",
    ),
    (
        "spread",
        "src/kwb/eval/market_comparison.py",
        'if ask - bid > Decimal("0.10"):',
        "if False:",
        "tests/test_market_comparison.py::test_any_invalid_bracket_quote_excludes_the_entire_day_with_a_reason[wide]",
    ),
    (
        "normalization",
        "src/kwb/eval/market_comparison.py",
        "float(p / total)",
        "float(p)",
        "tests/test_market_comparison.py::test_market_probabilities_sum_to_one_and_preserve_the_raw_midpoint_sum",
    ),
    (
        "raw-midpoint-sum",
        "src/kwb/eval/market_comparison.py",
        '"raw_midpoint_sum_exact": str(total)',
        '"raw_midpoint_sum_exact": str(Decimal(1))',
        "tests/test_market_comparison.py::test_market_probabilities_sum_to_one_and_preserve_the_raw_midpoint_sum",
    ),
    (
        "collection-gap",
        "src/kwb/eval/market_comparison.py",
        "if as_of - quote.quote_at > max_age:",
        "if False:",
        "tests/test_market_comparison.py::test_the_known_collection_gap_is_ledgered_and_never_bridged",
    ),
    (
        "coverage",
        "src/kwb/eval/market_comparison.py",
        "ledger.append(",
        "[].append(",
        "tests/test_market_comparison.py::test_every_target_date_is_either_scored_or_ledgered_exactly_once",
    ),
    (
        "rps",
        "src/kwb/eval/scoring.py",
        "fsum(errors) / (len(ordered_tickers) - 1)",
        "fsum(errors) / len(ordered_tickers)",
        "tests/test_pricing.py::test_ranked_probability_score_averages_the_ordered_cumulative_threshold_errors",
    ),
    (
        "bootstrap",
        "src/kwb/eval/market_comparison.py",
        "random.Random(seed)",
        "random.Random(seed+1)",
        "tests/test_market_comparison.py::test_the_circular_block_bootstrap_matches_an_independent_seeded_reference",
    ),
    (
        "missing-settlements",
        "src/kwb/eval/market_comparison.py",
        "if missing:",
        "if False:",
        "tests/test_market_comparison.py::test_earlier_quoted_dates_without_settlements_stop_before_scoring",
    ),
    (
        "frozen-cutoff",
        "src/kwb/store.py",
        "cutoff <= as_of",
        "True",
        "tests/test_market_comparison.py::test_frozen_prediction_reads_exclude_future_decision_cutoffs_and_detect_tampering",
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
        command = [sys.executable, "-m", "pytest", test, "-q"]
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
