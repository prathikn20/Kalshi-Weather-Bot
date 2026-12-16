"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = args.root
    rows = json.loads((s / "coverage-rows.json").read_text())
    samples = json.loads((s / "grib-samples.json").read_text())

    def get(name):
        return [r for r in rows if r["source"] == name and "Size" in r]

    result = {}
    for name in ["NBS", "NBP"]:
        selected = get(name)
        if name == "NBP":
            selected = [r for r in selected if r["cycle_date"] >= "2020-09-29"]
        result[name] = {
            "profile_days": len(selected),
            "data_bytes": sum(int(r["Size"]) for r in selected),
            "get_requests": len(selected),
            "pacing_floor_seconds": len(selected),
        }
    # Core mean and standard deviation are adjacent messages; one range gets both.
    core = [r for r in samples if "/core/" in r["key"]]
    pair_sizes = [r["fields"][1]["range"][1] - r["fields"][0]["range"][0] + 1 for r in core]
    selected = get("NBM core")
    legacy = [r for r in selected if "/grib2/" in r["Key"]]
    modern = [r for r in selected if "/core/" in r["Key"]]
    result["NBM core mean+SD"] = {
        "profile_days": len(selected),
        "legacy_master_days": len(legacy),
        "legacy_full_bytes": sum(int(r["Size"]) for r in legacy),
        "data_bytes_low": sum(int(r["Size"]) for r in legacy) + len(modern) * min(pair_sizes),
        "data_bytes_high": sum(int(r["Size"]) for r in legacy) + len(modern) * max(pair_sizes),
        "get_requests": len(legacy) + 2 * len(modern),
        "pacing_floor_seconds": len(legacy) + 2 * len(modern),
        "sample_pair_bytes": pair_sizes,
    }
    # Three percentiles demonstrate a useful bounded distribution input, without
    # downloading every percentile or treating it as a new fitted model.
    qmd = [r for r in samples if "/qmd/" in r["key"]]
    qmd_sizes = [sum(f["bytes"] for f in r["fields"]) for r in qmd]
    n = len(get("NBM qmd"))
    result["NBM qmd P10/P50/P90"] = {
        "profile_days": n,
        "data_bytes_low": n * min(qmd_sizes),
        "data_bytes_high": n * max(qmd_sizes),
        "get_requests": 4 * n,
        "pacing_floor_seconds": 4 * n,
        "sample_triplet_bytes": qmd_sizes,
    }
    hrrr = [r["fields"][0]["bytes"] for r in samples if r["bucket"] == "noaa-hrrr-bdp-pds"]
    n = len(get("HRRR"))
    result["HRRR hourly 2mTMP"] = {
        "profile_days": n,
        "hours_per_day": 24,
        "data_bytes_low": 24 * n * min(hrrr),
        "data_bytes_high": 24 * n * max(hrrr),
        "get_requests": 48 * n,
        "pacing_floor_seconds": 48 * n,
        "sample_message_bytes": hrrr,
    }
    gefs = [r for r in samples if r["bucket"] == "noaa-gefs-pds"]
    old = [
        f["bytes"]
        for r in gefs
        if "/atmos/" not in r["key"]
        for f in r["fields"]
        if f["grib"]["shortName"] == "TMAX"
    ]
    modern = [
        f["bytes"]
        for r in gefs
        if "/atmos/" in r["key"]
        for f in r["fields"]
        if f["grib"]["shortName"] == "TMAX"
    ]
    days = get("GEFS")
    oldn = sum("/atmos/" not in r["Key"] for r in days)
    newn = len(days) - oldn
    requests = 2 * 5 * (21 * oldn + 31 * newn)
    result["GEFS member 6hTMAX"] = {
        "profile_days": len(days),
        "old_member_days": oldn,
        "modern_member_days": newn,
        "windows_per_member": 5,
        "data_bytes_low": 5 * (21 * oldn * min(old) + 31 * newn * min(modern)),
        "data_bytes_high": 5 * (21 * oldn * max(old) + 31 * newn * max(modern)),
        "get_requests": requests,
        "pacing_floor_seconds": requests,
        "sample_old_message_bytes": old,
        "sample_modern_message_bytes": modern,
    }
    (s / "cost-projections.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
