"""Rebuild original NYC predictions exactly; never calculate new test scores."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from kwb.forecast.baseline2 import Baseline2, Baseline2Config
from kwb.forecast.baselines import Baseline1, Baseline1Config
from kwb.store import Store, atomic_json


def station_snapshot(root):
    horizon = datetime.max.replace(tzinfo=UTC)
    groups = {
        "ndfd": Store(root / "data/nws_forecasts").get_forecasts("KNYC", horizon),
        "cli_issuances": Store(root / "data/climate").get_climate_issuances("KNYC", horizon),
        "nbp": Store(root / "data/nbm_text").get_nbp_forecasts("KNYC", horizon),
        "nbs": Store(root / "data/nbm_text").get_nbs_forecasts("KNYC", horizon),
    }
    return {
        name: sorted(
            [r.model_dump(mode="json") for r in rows], key=lambda x: json.dumps(x, sort_keys=True)
        )
        for name, rows in groups.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    before = args.root / "state/phase3-cities/nyc-before"
    for name, rows in station_snapshot(args.root).items():
        expected = json.loads((before / (name + ".json")).read_bytes())["rows"]
        if expected != rows:
            raise RuntimeError("STOP: stored KNYC rows changed: " + name)
    horizon = datetime(2026, 12, 13, 18, tzinfo=UTC)
    forecasts = Store(args.root / "data/nws_forecasts").forecast_reader("KNYC", horizon)
    climate = Store(args.root / "data/climate").climate_reader("KNYC", horizon)
    nbm = Store(args.root / "data/nbm_text").nbm_text_reader("KNYC", horizon)
    c1 = json.loads((args.root / "config/baseline1.json").read_bytes())["selected"]
    c2 = json.loads((args.root / "config/baseline2.json").read_bytes())["selected"]
    for name, model, path in [
        (
            "baseline1",
            Baseline1(forecasts, climate, Baseline1Config(**c1)),
            "state/phase2-finish/pr2-test",
        ),
        (
            "baseline2",
            Baseline2(nbm, forecasts, climate, Baseline2Config.from_dict(c2)),
            "state/phase3-baseline2/pr2-test",
        ),
    ]:
        old = Store(args.root / path).get_frozen_predictions("KNYC", datetime.now(UTC))
        rebuilt = []
        for row in old:
            day = datetime.fromisoformat(row["day"]).date()
            dist = model.predict("KNYC", day, datetime.fromisoformat(row["as_of"]))
            document = json.loads(json.dumps(dist.to_dict()))
            if document != row["distribution"]:
                atomic_json(
                    args.output / "mismatch.json",
                    dict(day=row["day"], model=name, expected=row["distribution"], actual=document),
                )
                raise RuntimeError(f"STOP: {name} KNYC prediction changed on {day}")
            rebuilt.append({**row, "distribution": document})
        atomic_json(args.output / (name + "-predictions.json"), {"predictions": rebuilt})
        print(name, len(rebuilt), "predictions exactly identical", flush=True)
    atomic_json(
        args.output / "proof.json",
        dict(
            stored_rows_identical=True, both_prediction_sets_identical=True, scoring_performed=False
        ),
    )
    manifest = json.loads((before / "manifest.json").read_bytes())
    for name, value in manifest.items():
        if (
            isinstance(value, str)
            and hashlib.sha256((args.root / name).read_bytes()).hexdigest() != value
        ):
            raise RuntimeError("STOP: pinned NYC config/frozen file changed: " + name)


if __name__ == "__main__":
    main()
