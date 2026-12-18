"""Fixed first-label scores and a separate, local-only one-look comparison."""

import argparse
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import fmean

from kwb.eval.baseline1 import score_prediction
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.ops.live_log import encoded, recipes, sha
from kwb.store import LiveHistoryStore


def prepare_scores(log, labels, now):
    receipts = {r["day"]: r for r in log.get_log_records("receipts")}
    scores = {(r["day"], r["station"]): r for r in log.get_log_records("scores")}
    missing = {(r["day"], r["station"]) for r in log.get_log_records("missing")}
    additions = {}
    known_labels = {r["identity"] for r in log.get_log_records("labels") if "identity" in r}
    for forecast in log.get_live_forecasts():
        receipt = receipts.get(str(forecast.day))
        if receipt is None or receipt["status"] not in {"live", "replay"}:
            continue
        stop = datetime.combine(forecast.day + timedelta(days=10), datetime.min.time(), UTC)
        for station in forecast.stations:
            key = str(forecast.day), station.station
            issuances = sorted(
                (
                    r
                    for r in labels.get_climate_issuances(station.station, now)
                    if r.target_date == forecast.day
                ),
                key=lambda r: (r.available_at, r.issued_at, r.product_id),
            )
            for row in issuances:
                identity = sha(
                    encoded(
                        dict(station=row.station, day=str(row.target_date), product=row.product_id)
                    )
                )
                if identity not in known_labels:
                    additions[f"labels/{identity}.json"] = encoded(
                        dict(identity=identity, row=row.model_dump(mode="json"))
                    )
            if (
                key in scores
                or key in missing
                or (station.baseline2 is None and station.neural is None)
            ):
                continue
            final = [
                r for r in issuances if r.label is not None and r.available_at <= min(now, stop)
            ]
            if final:
                label = final[0]
                b = (
                    None
                    if station.baseline2 is None
                    else score_prediction(
                        IntegerNormalHigh.from_dict(station.baseline2), label.label, forecast.day
                    )["crps"]
                )
                n = (
                    None
                    if station.neural is None
                    else score_prediction(
                        IntegerNormalMixture.from_dict(station.neural), label.label, forecast.day
                    )["crps"]
                )
                record = dict(
                    day=str(forecast.day),
                    station=station.station,
                    label=label.model_dump(mode="json"),
                    baseline2_crps=b,
                    neural_crps=n,
                    difference=None if b is None or n is None else n - b,
                    mode=receipt["status"],
                )
                additions[f"scores/{forecast.day}-{station.station}.json"] = encoded(record)
            elif now >= stop:
                additions[f"missing/{forecast.day}-{station.station}.json"] = encoded(
                    dict(
                        day=str(forecast.day),
                        station=station.station,
                        reason="final CLI label missing at ten-day cutoff",
                        mode=receipt["status"],
                    )
                )
    return additions


def cohort(log):
    receipts = {r["day"]: r for r in log.get_log_records("receipts")}
    scores = {
        (r["day"], r["station"]): r for r in log.get_log_records("scores") if r["mode"] == "live"
    }
    missing = {
        (r["day"], r["station"]) for r in log.get_log_records("missing") if r["mode"] == "live"
    }
    daily = []
    for forecast in log.get_live_forecasts():
        day = str(forecast.day)
        if forecast.mode != "candidate":
            continue
        if day not in receipts:
            raise ValueError("Earlier forecast publication is still unconfirmed")
        if receipts[day]["status"] != "live":
            continue
        stations = [
            r.station for r in forecast.stations if r.baseline2 is not None or r.neural is not None
        ]
        if any((day, s) not in scores and (day, s) not in missing for s in stations):
            break  # Never jump an unresolved earlier live date.
        rows = [
            scores[day, s]
            for s in stations
            if (day, s) in scores and scores[day, s]["difference"] is not None
        ]
        if len(rows) >= 4:
            daily.append(
                dict(
                    day=day,
                    stations=[r["station"] for r in rows],
                    difference=fmean(r["difference"] for r in rows),
                )
            )
        if len(daily) == 90:
            return daily
    raise ValueError("Fewer than 90 qualifying dates with every earlier live date settled")


def verdict(log, output):
    if os.environ.get("GITHUB_ACTIONS"):
        raise ValueError("The verdict is a separate local command only")
    recipes()
    daily = cohort(log)
    # Exclusive claim is in the log root, not under the caller-selected output path.
    claim = log.root / "one-look-started.json"
    with claim.open("xb") as stream:
        stream.write(encoded(dict(daily=daily, at=datetime.now(UTC).isoformat())))
    from kwb.eval.blend import inference

    result = inference([r["difference"] for r in daily], seed=20261218)
    lo, hi = result["interval_95"]
    result.update(
        daily=daily,
        verdict="the neural model beats Baseline 2"
        if hi < 0
        else "Baseline 2 wins"
        if lo > 0
        else "not distinguishable",
    )
    with output.open("xb") as stream:
        stream.write(encoded(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    verdict(LiveHistoryStore(args.log_root), args.output)


if __name__ == "__main__":
    main()
