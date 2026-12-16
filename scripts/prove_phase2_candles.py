"""Prove candle availability, adapter, gates and acquisition boundaries."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MUTATIONS = [
    (
        "event-guard-boundary",
        "src/kwb/eval/candle_comparison.py",
        "> timedelta(minutes=60)",
        ">= timedelta(minutes=60)",
        "tests/test_kalshi_candles.py::test_the_event_activity_guard_accepts_exactly_sixty_minutes_and_rejects_one_microsecond_more",
    ),
    (
        "quiet-bracket",
        "src/kwb/eval/candle_comparison.py",
        "max(c.end_period_at for c in by_ticker.values())",
        "min(c.end_period_at for c in by_ticker.values())",
        "tests/test_kalshi_candles.py::test_an_old_quiet_bracket_is_kept_when_another_bracket_in_the_event_is_active",
    ),
    (
        "late-open",
        "src/kwb/eval/candle_comparison.py",
        "if any(m.open_time > as_of for m in markets):",
        "if False:",
        "tests/test_kalshi_candles.py::test_missing_brackets_and_late_open_markets_are_ledgered_without_moving_the_decision_time",
    ),
    (
        "gate-a-blocks",
        "src/kwb/eval/candle_comparison.py",
        'if not gate_a["passed"] or not gate_b["passed"]:',
        'if not gate_b["passed"]:',
        "tests/test_kalshi_candles.py::test_either_failed_agreement_gate_blocks_the_scoring_call[False-True]",
    ),
    (
        "gate-b-blocks",
        "src/kwb/eval/candle_comparison.py",
        'if not gate_a["passed"] or not gate_b["passed"]:',
        'if not gate_a["passed"]:',
        "tests/test_kalshi_candles.py::test_either_failed_agreement_gate_blocks_the_scoring_call[True-False]",
    ),
    (
        "gate-a-threshold",
        "src/kwb/eval/candle_comparison.py",
        "total > 0 and matched * 100 >= 95 * total",
        "total > 0 and matched * 100 > 95 * total",
        "tests/test_kalshi_candles.py::test_gate_a_requires_ninety_five_percent_of_all_bracket_days_including_missing_candles",
    ),
    (
        "gate-b-minimum",
        "src/kwb/eval/candle_comparison.py",
        "total >= 500 and matched * 100 >= 95 * total",
        "total >= 400 and matched * 100 >= 95 * total",
        "tests/test_kalshi_candles.py::test_gate_b_checks_every_old_snapshot_in_its_age_band_and_requires_five_hundred",
    ),
    (
        "shared-comparison",
        "src/kwb/eval/candle_comparison.py",
        "return common.compare_day(",
        'return (None, "bypassed"); common.compare_day(',
        "tests/test_kalshi_candles.py::test_candle_comparisons_reuse_the_collected_day_validity_scoring_and_verdict_functions",
    ),
    (
        "inclusive-availability",
        "src/kwb/store.py",
        '"WHERE series_ticker = ? AND available_at <= ?"',
        '"WHERE series_ticker = ? AND available_at < ?"',
        "tests/test_kalshi_candles.py::test_candles_become_visible_exactly_sixty_seconds_after_period_end",
    ),
    (
        "resume-completion",
        "src/kwb/collectors/kalshi_candles.py",
        "if key in ledger:",
        "if False:",
        "tests/test_kalshi_candles.py::test_resuming_candle_collection_repeats_no_completed_requests_even_after_a_ledger_crash",
    ),
    (
        "pacing",
        "src/kwb/collectors/kalshi_candles.py",
        "delay = 1 - (self.now() - last).total_seconds()",
        "delay = 0 - (self.now() - last).total_seconds()",
        "tests/test_kalshi_candles.py::test_candle_requests_are_spaced_at_least_one_second_apart_across_resumes",
    ),
    (
        "no-retry",
        "src/kwb/collectors/kalshi_candles.py",
        "if status != 200:",
        "if False:",
        "tests/test_kalshi_candles.py::test_any_candle_rate_limit_response_is_archived_and_stops_without_a_retry",
    ),
    (
        "overlap-conflict",
        "src/kwb/store.py",
        'raise StoreError("Overlapping candle periods disagree")',
        "pass",
        "tests/test_kalshi_candles.py::test_inclusive_chunk_overlaps_preserve_identical_rows_and_conflicting_quotes_raise",
    ),
    (
        "raw-body",
        "src/kwb/collectors/kalshi_candles.py",
        "**body_fields(body),",
        '**body_fields(b"changed"),',
        "tests/test_kalshi_candles.py::test_candle_responses_are_archived_unmodified_before_they_can_be_parsed",
    ),
    (
        "resume-real-rows",
        "src/kwb/collectors/kalshi_candles.py",
        "if key in ledger:",
        "if False:",
        "tests/test_kalshi_candles.py::test_a_resumed_real_candle_run_has_identical_rows_to_an_uninterrupted_run",
    ),
    (
        "gate-b-threshold",
        "src/kwb/eval/candle_comparison.py",
        "total >= 500 and matched * 100 >= 95 * total",
        "total >= 500 and matched * 100 > 95 * total",
        "tests/test_kalshi_candles.py::test_gate_b_checks_every_old_snapshot_in_its_age_band_and_requires_five_hundred",
    ),
    (
        "latest-visible",
        "src/kwb/eval/candle_comparison.py",
        "c.end_period_at > by_ticker[c.ticker].end_period_at",
        "c.end_period_at < by_ticker[c.ticker].end_period_at",
        "tests/test_kalshi_candles.py::test_each_bracket_uses_the_latest_visible_candle_since_open_without_a_bracket_age_limit",
    ),
    (
        "availability-lag",
        "src/kwb/parse/kalshi_candles.py",
        "available_at=period + timedelta(seconds=60)",
        "available_at=period + timedelta(seconds=59)",
        "tests/test_kalshi_candles.py::test_candles_become_visible_exactly_sixty_seconds_after_period_end",
    ),
    (
        "separate-period",
        "src/kwb/eval/candle_comparison.py",
        'r["day"] < "2026-10-07"',
        'r["day"] <= "2026-10-07"',
        "tests/test_kalshi_candles.py::test_candle_history_keeps_the_full_window_and_precollection_result_separate_without_refitting",
    ),
    (
        "event-history-cutoff",
        "src/kwb/store.py",
        '"AND available_at >= ? AND available_at <= ? ORDER BY available_at, ticker, source_id"',
        '"AND available_at >= ? AND available_at < ? ORDER BY available_at, ticker, source_id"',
        "tests/test_kalshi_candles.py::test_the_event_snapshot_history_accessor_matches_plain_reads_at_microsecond_boundaries",
    ),
    (
        "shared-verdict",
        "src/kwb/eval/candle_comparison.py",
        "common.summarize_comparison(rows, ledger)",
        "descriptive(rows)",
        "tests/test_kalshi_candles.py::test_candle_history_keeps_the_full_window_and_precollection_result_separate_without_refitting",
    ),
    (
        "atomic-raw-publication",
        "src/kwb/collectors/kalshi_candles.py",
        'with temporary.open("xb") as stream:',
        'with path.open("xb") as stream:',
        "tests/test_kalshi_candles.py::test_interrupted_raw_publication_leaves_no_partial_response_that_a_resume_can_parse",
    ),
    (
        "fractional-open",
        "src/kwb/parse/kalshi_candles.py",
        "start < floor(opened.timestamp())",
        "start < opened.timestamp()",
        "tests/test_kalshi_candles.py::test_real_fractional_market_open_times_accept_the_documented_integer_second_request_boundary",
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
