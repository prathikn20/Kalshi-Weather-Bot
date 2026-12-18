"""Real-history feature/prediction oracle and quarter-boundary rehearsal."""

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import decision_time
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.ops.live_features import feature_differences
from kwb.ops.live_log import decoded, encoded, feature_engine, fit_hash, models, sha
from kwb.store import LiveHistoryStore


def reference(root, output):
    from kwb.eval.neural import setup

    features, *_ = setup(root, decision_time(date(2026, 12, 14)))
    neural = decoded((root / "state/phase3-neural/test/predictions.json").read_bytes())[
        "predictions"
    ]
    baseline = []
    for station in ("KNYC", "KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KPHL"):
        path = root / (
            "state/phase3-baseline2/pr2-test/predictions.json"
            if station == "KNYC"
            else f"state/phase3-cities/test/{station}/predictions.json"
        )
        document = decoded(path.read_bytes())
        baseline.extend(dict(r, station=station) for r in document["predictions"])
    b = {(r["station"], r["day"]): r["distribution"] for r in baseline}
    rows = []
    for r in neural:
        if not "2026-12-05" <= r["day"] <= "2026-12-14":
            continue
        row = features.row(
            r["station"],
            date.fromisoformat(r["day"]),
            datetime.fromisoformat(r["as_of"]),
            feature_set="L",
        )
        rows.append(
            dict(
                station=r["station"],
                day=r["day"],
                values=row.values,
                eligible=row.eligible,
                anchor=row.anchor,
                reasons=[],
                baseline2=b[r["station"], r["day"]],
                neural=r["distribution"],
            )
        )
    assert len(rows) == 70
    output.write_bytes(encoded(dict(rows=rows)))


def check(log, reference_path, output, *, features_only=False, retrain=False):
    rows = decoded(reference_path.read_bytes())["rows"]
    store = LiveHistoryStore(log)
    first = date(2026, 12, 14)
    features = feature_engine(store, decision_time(date(2026, 12, 14)))
    maxes = dict(center=0.0, scale=0.0, cdf=0.0)
    additions = {}
    differences = []
    failures = []
    if not features_only:
        baseline, neural, _ = models(store, log, first, additions)
    for r in rows:
        day = date.fromisoformat(r["day"])
        station = r["station"]
        row = features.row(station, day, decision_time(day), feature_set="L")
        differences.extend(feature_differences(row, r, platform=sys.platform))
        if features_only:
            continue
        actual = [
            baseline.predict(station, day, decision_time(day)),
            neural.predict(station, day, decision_time(day)),
        ]
        expected = [
            IntegerNormalHigh.from_dict(r["baseline2"]),
            IntegerNormalMixture.from_dict(r["neural"]),
        ]
        for a, b in zip(actual, expected, strict=True):
            maxes["center"] = max(maxes["center"], abs(a.mean - b.mean))
            maxes["scale"] = max(maxes["scale"], abs(a.standard_deviation - b.standard_deviation))
            maxes["cdf"] = max(maxes["cdf"], *(abs(a.cdf(x) - b.cdf(x)) for x in range(-30, 131)))
    if not features_only:
        tolerance = (1e-6, 1e-7) if sys.platform == "darwin" else (0.01, 0.001)
        assert (
            maxes["center"] <= tolerance[0]
            and maxes["scale"] <= tolerance[0]
            and maxes["cdf"] <= tolerance[1]
        ), maxes
    from kwb.forecast.neural.config import NeuralConfig

    cfg = NeuralConfig.from_dict(decoded(Path("config/neural1.json").read_bytes())["selected"])
    quarter = date(2026, 10, 1)
    rebuilt_hash = fit_hash(features, quarter, cfg)
    expected_hash = decoded((log / "fits/2026-10-01.json").read_bytes())["training_rows_sha256"]
    hash_matches = rebuilt_hash == expected_hash
    calendar_reference = decoded(
        Path("tests/fixtures/live_log/calendar-reference.json").read_bytes()
    )
    training_rows = features.training_rows(quarter, decision_time(quarter), feature_set="L")
    calendar = {str(r.day): r.values[14:16] for r in training_rows}
    calendar_differences = []
    for day, values in calendar.items():
        for name, actual, expected in zip(
            ("day_sin", "day_cos"), values, calendar_reference[day], strict=True
        ):
            if actual != expected:
                item = dict(
                    date=day,
                    feature=name,
                    actual=actual,
                    expected=expected,
                    size=abs(actual - expected),
                )
                calendar_differences.append(item)
                assert item["size"] <= (0.0 if sys.platform == "darwin" else 1e-15), item
    result = dict(
        training_rows_sha256=rebuilt_hash,
        expected_training_rows_sha256=expected_hash,
        training_hash_matches=hash_matches,
        calendar_dates=len(calendar),
        calendar_differences=calendar_differences,
        differing_month_days=len({r["date"][5:] for r in calendar_differences}),
        platform=sys.platform,
        dates=10,
        station_days=len(rows),
        features_exact=not differences,
        feature_differences=differences,
        max_differences=maxes,
    )
    for difference in differences:
        print(json.dumps(difference), flush=True)
    failures = [r for r in differences if not r["allowed"]]
    if failures or not hash_matches:
        output.write_bytes(encoded(result))
        raise ValueError(
            f"Unapproved feature differences: {len(failures)}; training hash matches: {hash_matches}"
        )
    if retrain:
        from kwb.forecast.neural.config import NeuralConfig
        from kwb.forecast.neural.model import NeuralForecaster

        cfg = NeuralConfig.from_dict(decoded(Path("config/neural1.json").read_bytes())["selected"])
        fresh = NeuralForecaster(
            features,
            cfg,
            on_fit=lambda q, fits, ledger: additions.update(
                {f"fits/{q}.json": encoded(dict(fits=fits, training_ledger=ledger))}
            ),
        )
        quarter = date(2026, 10, 1)
        fresh.predict("KNYC", quarter, decision_time(quarter))
        retrain_maxes = dict(center=0.0, scale=0.0, cdf=0.0)
        for r in rows:
            day = date.fromisoformat(r["day"])
            dist = fresh.predict(r["station"], day, decision_time(day))
            original = IntegerNormalMixture.from_dict(r["neural"])
            retrain_maxes["center"] = max(retrain_maxes["center"], abs(dist.mean - original.mean))
            retrain_maxes["scale"] = max(
                retrain_maxes["scale"], abs(dist.standard_deviation - original.standard_deviation)
            )
            retrain_maxes["cdf"] = max(
                retrain_maxes["cdf"], *(abs(dist.cdf(x) - original.cdf(x)) for x in range(-30, 131))
            )
        result["retraining_max_differences"] = retrain_maxes
        result["retrained_weights_sha256"] = sha(additions["fits/2026-10-01.json"])
        result["retrained_fits"] = decoded(additions["fits/2026-10-01.json"])
    output.write_bytes(encoded(result))
    print(json.dumps({k: v for k, v in result.items() if k != "retrained_fits"}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("reference", "features", "predictions", "retrain"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--log", type=Path)
    parser.add_argument(
        "--reference", type=Path, default=Path("tests/fixtures/live_log/reference.json")
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "reference":
        reference(args.root, args.output)
    else:
        check(
            args.log,
            args.reference,
            args.output,
            features_only=args.command == "features",
            retrain=args.command == "retrain",
        )


if __name__ == "__main__":
    main()
