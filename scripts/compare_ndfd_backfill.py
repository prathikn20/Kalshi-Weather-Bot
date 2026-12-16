"""Compare the bounded D-1 selection at old and measured L against PR #21."""

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from kwb.collectors.ndfd_cache import NDFDCache
from kwb.ops.ndfd_backfill import project
from kwb.ops.ndfd_point_check import load_stations
from kwb.ops.ndfd_survey import enforce_cap
from kwb.parse.ndfd import NoQualifyingIssuance, ObjectInfo, select_forecast
from kwb.parse.ndfd_decode import decode_grib
from kwb.store import atomic_json


def compare(inventory, original, cache):
    objects = [ObjectInfo(**r) for r in inventory["objects"]]
    projections = {
        seconds: project(objects, date(2026, 10, 8), date(2026, 11, 14), seconds)
        for seconds in (7200, 900)
    }
    union = {o["key"]: o for p in projections.values() for o in p["objects"]}
    total = {
        "complete": True,
        "total_objects": len(union),
        "total_bytes": sum(o["size"] for o in union.values()),
    }
    print({"comparison_projection": total}, flush=True)
    enforce_cap(total)
    station = next(s for s in load_stations() if s.station == "KNYC")
    decoded = {}
    results = {}
    for seconds, projection in projections.items():
        rows = []
        for item in projection["days"]:
            day = date.fromisoformat(item["day"])
            selected = None
            from datetime import datetime

            as_of = datetime.fromisoformat(item["as_of"])
            for key in item["candidates"]:
                identity = (seconds, key)
                if identity not in decoded:
                    obj = ObjectInfo(**union[key])
                    decoded[identity] = tuple(
                        decode_grib(
                            cache.fetch_object(obj), obj, [station], lag=timedelta(seconds=seconds)
                        )
                    )
                try:
                    selected = select_forecast(
                        decoded[identity], "KNYC", day, as_of, lag=timedelta(seconds=seconds)
                    )
                except NoQualifyingIssuance:
                    continue
                break
            rows.append(
                {
                    "day": item["day"],
                    "key": selected.obj.key if selected else None,
                    "native_fahrenheit": selected.native_fahrenheit if selected else None,
                    "fahrenheit": selected.fahrenheit if selected else None,
                }
            )
        results[seconds] = rows
    baseline = {
        r["day"]: r
        for r in original["records"]
        if r["station"] == "KNYC" and r["decision"] == "primary"
    }
    old, new = results[7200], results[900]
    differences = [
        {
            "day": a["day"],
            "old_key": a["key"],
            "new_key": b["key"],
            "old_native_fahrenheit": a["native_fahrenheit"],
            "new_native_fahrenheit": b["native_fahrenheit"],
            "old_fahrenheit": a["fahrenheit"],
            "new_fahrenheit": b["fahrenheit"],
        }
        for a, b in zip(old, new, strict=True)
        if a["key"] != b["key"]
        or a["native_fahrenheit"] != b["native_fahrenheit"]
        or a["fahrenheit"] != b["fahrenheit"]
    ]
    return {
        "projection": total,
        "days": len(old),
        "old_keys_match_original": sum(r["key"] == baseline[r["day"]]["key"] for r in old),
        "old_values_match_original": sum(
            r["native_fahrenheit"] == baseline[r["day"]]["forecast_f"] for r in old
        ),
        "changed_keys": sum(a["key"] != b["key"] for a, b in zip(old, new, strict=True)),
        "changed_native_values": sum(
            a["native_fahrenheit"] != b["native_fahrenheit"] for a, b in zip(old, new, strict=True)
        ),
        "old": old,
        "measured": new,
        "differences": differences,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--original", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cache = NDFDCache(args.cache)
    try:
        report = compare(
            json.loads(args.inventory.read_text()), json.loads(args.original.read_text()), cache
        )
        atomic_json(args.output, report)
        print({k: v for k, v in report.items() if k not in ("old", "measured", "differences")})
    finally:
        cache.close()


if __name__ == "__main__":
    main()
