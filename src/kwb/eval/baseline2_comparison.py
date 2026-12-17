"""Frozen Baseline 2 comparisons using the existing guarded comparison entrypoints."""

from collections import defaultdict
from datetime import date, datetime
from statistics import fmean

from kwb.eval import candle_comparison, market_comparison
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import FittedHigh


def model_verdict(result):
    result = dict(result)
    interval = result["interval_95"]
    result["verdict"] = (
        "Baseline 2 beats Baseline 1"
        if interval is not None and interval[1] < 0
        else "Baseline 1 beats Baseline 2"
        if interval is not None and interval[0] > 0
        else "not distinguishable"
    )
    return result


def paired_summary(rows, metric):
    rows = sorted(rows, key=lambda r: r["day"])
    quarters = defaultdict(list)
    for row in rows:
        d = date.fromisoformat(row["day"])
        quarters[f"{d.year}-Q{(d.month - 1) // 3 + 1}"].append(row)
    return dict(
        days_scored=len(rows),
        baseline2_mean=fmean(r["baseline2_" + metric] for r in rows) if rows else None,
        baseline1_mean=fmean(r["baseline1_" + metric] for r in rows) if rows else None,
        **model_verdict(
            market_comparison.bootstrap_difference(
                [r["baseline2_" + metric] - r["baseline1_" + metric] for r in rows]
            )
        ),
        quarters_descriptive={
            q: {
                "days_scored": len(rs),
                **{
                    model + "_mean": fmean(r[model + "_" + metric] for r in rs)
                    for model in ("baseline2", "baseline1")
                },
            }
            for q, rs in quarters.items()
        },
    )


def paired_brier(baseline2_rows, baseline1_rows):
    old = {r["day"]: r for r in baseline1_rows}
    rows = [
        dict(
            day=r["day"],
            baseline2_brier=r["model_brier"],
            baseline1_brier=old[r["day"]]["model_brier"],
        )
        for r in baseline2_rows
        if r["day"] in old
    ]
    return dict(rows=rows, summary=paired_summary(rows, "brier"))


def run_comparisons(
    nbm_predictions,
    baseline1_predictions,
    snapshots,
    candles,
    test_report,
    baseline1_test_report,
    baseline1_collected,
    baseline1_history,
    gate_a,
    gate_b,
    now,
    exceptions,
):
    frozen1 = {r["day"]: r for r in baseline1_predictions.get_frozen_predictions("KNYC", now)}
    old_scores = {r["day"]: r for r in baseline1_test_report["rows"]}
    new_scores = {r["day"]: r for r in test_report["rows"]}
    new_reasons = {r["day"]: r["reason"] for r in test_report["ledger"]}
    crps_rows, crps_ledger = [], []
    for day in sorted(set(frozen1) | set(new_scores)):
        if day not in new_scores:
            crps_ledger.append(
                {"day": day, "reason": new_reasons.get(day, "no Baseline 2 CLI score")}
            )
            continue
        if day not in old_scores:
            crps_ledger.append({"day": day, "reason": "no original Baseline 1 CLI score"})
            continue
        if day not in frozen1:
            raise ValueError("Original Baseline 1 score has no frozen prediction")
        old = old_scores[day]
        row = new_scores[day]
        old_dist = FittedHigh.from_dict(frozen1[day]["distribution"])
        if old_dist.raw_forecast + old["raw_error"] != row["observation"]:
            raise ValueError("Frozen baseline scores use different CLI observations")
        crps_rows.append(dict(day=day, baseline2_crps=row["crps"], baseline1_crps=old["crps"]))
    collected_days = [date.fromisoformat(r["day"]) for r in baseline1_collected["rows"]]
    collected = market_comparison.collected_comparison(
        snapshots,
        nbm_predictions,
        collected_days,
        now,
        exceptions,
        distribution_loader=IntegerNormalHigh.from_dict,
    )
    history = candle_comparison.run_history(
        candles,
        snapshots,
        nbm_predictions,
        gate_a,
        gate_b,
        run_time=now,
        start=date.fromisoformat(baseline1_history["first_target"]),
        end=date.fromisoformat(baseline1_history["last_target"]),
        exceptions=exceptions,
        distribution_loader=IntegerNormalHigh.from_dict,
    )
    before = [r for r in history["rows"] if r["day"] < "2026-10-07"]
    return dict(
        a_crps=dict(rows=crps_rows, ledger=crps_ledger, summary=paired_summary(crps_rows, "crps")),
        b_collected=collected,
        c_candles=history,
        d_brier=dict(
            collected=paired_brier(collected["rows"], baseline1_collected["rows"]),
            candles=paired_brier(history["rows"], baseline1_history["rows"]),
            before_collected=paired_brier(
                before, [r for r in baseline1_history["rows"] if r["day"] < "2026-10-07"]
            ),
        ),
    )


def main():
    import argparse
    import json
    from pathlib import Path

    from kwb.parse.settlements import exception_events
    from kwb.store import Store, atomic_json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--test-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = args.root / "state/phase2-finish"
    old_collected = json.loads((previous / "pr3-comparison.json").read_bytes())
    old_history = json.loads((previous / "pr4-history.json").read_bytes())
    import hashlib

    old_payload = (previous / "pr2-test/report.json").read_bytes()
    old_manifest = json.loads((previous / "pr2-test/frozen-manifest.json").read_bytes())
    if hashlib.sha256(old_payload).hexdigest() != old_manifest["files"]["report.json"]:
        raise ValueError("Frozen Baseline 1 score report integrity mismatch")
    old_test_report = json.loads(old_payload)
    new_payload = args.test_report.read_bytes()
    new_manifest = json.loads((args.predictions / "frozen-manifest.json").read_bytes())
    if hashlib.sha256(new_payload).hexdigest() != new_manifest["files"]["report.json"]:
        raise ValueError("Frozen Baseline 2 score report integrity mismatch")
    test_report = json.loads(new_payload)
    cutoff = datetime.fromisoformat(test_report["label_as_of"])
    snapshots = Store(args.root / "data/kalshi")
    candles = Store(args.root / "data/kalshi_candles")
    # Re-evaluate the established gates; a failed gate still blocks run_history.
    a = candle_comparison.agreement_gate_a(old_collected["rows"], candles)
    b = candle_comparison.agreement_gate_b(
        snapshots.get_observed_target_dates("KXHIGHNY", cutoff),
        snapshots,
        candles,
        json.loads((previous / "pr4-market-metadata.json").read_bytes()),
    )
    atomic_json(args.output / "gate-a.json", a)
    atomic_json(args.output / "gate-b.json", b)
    result = run_comparisons(
        Store(args.predictions),
        Store(previous / "pr2-test"),
        snapshots,
        candles,
        test_report,
        old_test_report,
        old_collected,
        old_history,
        a,
        b,
        cutoff,
        exception_events(Path("config/settlement_exceptions.csv")),
    )
    # Quarter means are descriptive; no quarter-specific inference or selection.
    groups = defaultdict(list)
    for row in result["b_collected"]["rows"]:
        d = date.fromisoformat(row["day"])
        groups[f"{d.year}-Q{(d.month - 1) // 3 + 1}"].append(row)
    result["b_collected"]["quarters_descriptive"] = {
        q: candle_comparison.descriptive(rs) for q, rs in groups.items()
    }
    atomic_json(args.output / "comparisons.json", result)
    print(json.dumps({key: value.get("summary", {}) for key, value in result.items()}, indent=2))


if __name__ == "__main__":
    main()
