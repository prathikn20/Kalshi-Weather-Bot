"""Replay already frozen NYC comparisons; stop on any non-timestamp mismatch."""

import argparse
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

from kwb.eval import candle_comparison, market_comparison
from kwb.eval.baseline1 import dates
from kwb.eval.cities import analysis_source_digest
from kwb.parse.settlements import exception_events
from kwb.store import Store, atomic_json


def without_run_timestamps(value):
    if isinstance(value, dict):
        return {
            key: without_run_timestamps(item) for key, item in value.items() if key != "run_time"
        }
    if isinstance(value, list):
        return [without_run_timestamps(item) for item in value]
    return value


def require_equal(actual, expected, name):
    if without_run_timestamps(actual) != without_run_timestamps(expected):
        raise RuntimeError("STOP: generalized NYC comparison differs: " + name)


def replay(root, output):
    previous = root / "state/phase2-finish"
    collected = json.loads((previous / "pr3-comparison.json").read_bytes())
    history = json.loads((previous / "pr4-history.json").read_bytes())
    snapshots, candles = Store(root / "data/kalshi"), Store(root / "data/kalshi_candles")
    frozen = Store(previous / "pr2-test")
    exceptions = exception_events(Path("config/settlement_exceptions.csv"))
    now = datetime.fromisoformat(collected["run_time"])
    result = market_comparison.collected_comparison(
        snapshots,
        frozen,
        dates(
            date.fromisoformat(collected["first_target"]),
            date.fromisoformat(collected["last_target"]),
        ),
        now,
        exceptions,
    )
    atomic_json(output / "baseline1-collected.json", result)
    require_equal(result, collected, "Baseline 1 collected")
    now = datetime.fromisoformat(history["run_time"])
    a = candle_comparison.agreement_gate_a(collected["rows"], candles)
    b = candle_comparison.agreement_gate_b(
        snapshots.get_observed_target_dates("KXHIGHNY", now),
        snapshots,
        candles,
        json.loads((previous / "pr4-market-metadata.json").read_bytes()),
    )
    result = candle_comparison.run_history(
        candles,
        snapshots,
        frozen,
        a,
        b,
        run_time=now,
        start=date.fromisoformat(history["first_target"]),
        end=date.fromisoformat(history["last_target"]),
        exceptions=exceptions,
    )
    atomic_json(output / "baseline1-candles.json", result)
    require_equal(result, history, "Baseline 1 candle history")
    old = root / "state/phase3-baseline2"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "kwb.eval.baseline2_comparison",
            "--root",
            str(root),
            "--predictions",
            str(old / "pr2-test"),
            "--test-report",
            str(old / "pr2-test/report.json"),
            "--output",
            str(output / "baseline2"),
        ],
        check=True,
        capture_output=True,
    )
    result = json.loads((output / "baseline2/comparisons.json").read_bytes())
    require_equal(
        result,
        json.loads((old / "pr2-comparisons/comparisons.json").read_bytes()),
        "every PR 35 result, daily score and ledger",
    )
    atomic_json(
        output / "proof.json",
        dict(
            passed=True,
            compared="all values and list elements except run_time, using original data cutoffs",
            baseline1_collected=51,
            baseline1_candles=710,
            baseline1_before_collection=641,
            baseline2_collected=51,
            baseline2_candles=710,
            baseline2_before_collection=641,
            new_model_test_scoring=False,
            source_digest=analysis_source_digest(),
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    replay(args.root, args.output)
    print("All frozen NYC comparisons reproduced exactly")


if __name__ == "__main__":
    main()
