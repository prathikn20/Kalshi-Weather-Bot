"""Replay frozen Baseline 1 reports, requiring exact equality except run timestamps."""

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from kwb.eval import candle_comparison, market_comparison
from kwb.eval.baseline1 import dates
from kwb.parse.settlements import exception_events
from kwb.store import Store, atomic_json


def without_run_timestamps(value):
    if isinstance(value, dict):
        return {k: without_run_timestamps(v) for k, v in value.items() if k not in {"run_time"}}
    if isinstance(value, list):
        return [without_run_timestamps(v) for v in value]
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = args.root / "state/phase2-finish"
    collected = json.loads((previous / "pr3-comparison.json").read_bytes())
    history = json.loads((previous / "pr4-history.json").read_bytes())
    snapshots = Store(args.root / "data/kalshi")
    candles = Store(args.root / "data/kalshi_candles")
    frozen = Store(previous / "pr2-test")
    exceptions = exception_events(Path("config/settlement_exceptions.csv"))
    now = datetime.fromisoformat(collected["run_time"])
    replay = market_comparison.collected_comparison(
        snapshots,
        frozen,
        dates(
            date.fromisoformat(collected["first_target"]),
            date.fromisoformat(collected["last_target"]),
        ),
        now,
        exceptions,
    )
    atomic_json(args.output / "collected.json", replay)
    if without_run_timestamps(replay) != without_run_timestamps(collected):
        raise RuntimeError("STOP: frozen Baseline 1 collected report differs")
    now = datetime.fromisoformat(history["run_time"])
    a = candle_comparison.agreement_gate_a(collected["rows"], candles)
    b = candle_comparison.agreement_gate_b(
        snapshots.get_observed_target_dates("KXHIGHNY", now),
        snapshots,
        candles,
        json.loads((previous / "pr4-market-metadata.json").read_bytes()),
    )
    atomic_json(args.output / "gate-a.json", a)
    atomic_json(args.output / "gate-b.json", b)
    replay = candle_comparison.run_history(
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
    atomic_json(args.output / "candles.json", replay)
    if without_run_timestamps(replay) != without_run_timestamps(history):
        raise RuntimeError("STOP: frozen Baseline 1 candle report differs")
    atomic_json(
        args.output / "regression.json",
        dict(
            passed=True,
            comparison="every JSON field and list element except run_time; original data cutoffs",
            collected_days=len(collected["rows"]),
            candle_days=len(history["rows"]),
            before_collected_days=history["before_collected_period"]["days_scored"],
        ),
    )
    print("Frozen Baseline 1 default-loader reports reproduced exactly")


if __name__ == "__main__":
    main()
