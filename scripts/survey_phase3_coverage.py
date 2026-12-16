"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import json
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from survey_phase3_inputs import Survey, availability_status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = Survey(args.root)
    start, end = date(2020, 4, 16), date(2026, 12, 14)

    def lookup(bucket, key):
        return [r for r in s.listing(bucket, key, max_keys=10)["objects"] if r["Key"] == key]

    def corekey(d, h):
        old = d < date(2020, 9, 29)
        folder, kind = ("grib2", "master") if old else ("core", "core")
        f = 48 - h
        return f"blend.{d:%Y%m%d}/{h:02d}/{folder}/blend.t{h:02d}z.{kind}.f{f:03d}.co.grib2"

    def keyfor(source, d, h):
        if source == "NBS":
            return f"blend.{d:%Y%m%d}/{h:02d}/text/blend_nbstx.t{h:02d}z"
        if source == "NBP":
            return f"blend.{d:%Y%m%d}/{h:02d}/text/blend_nbptx.t{h:02d}z"
        if source == "NBM core":
            return corekey(d, h)
        if source == "NBM qmd":
            return f"blend.{d:%Y%m%d}/{h:02d}/qmd/blend.t{h:02d}z.qmd.f{54 - h:03d}.co.grib2"
        if source == "HRRR":
            return f"hrrr.{d:%Y%m%d}/conus/hrrr.t{h:02d}z.wrfsfcf{53 - h:02d}.grib2"
        old = d < date(2020, 9, 23) or (d == date(2020, 9, 23) and h < 12)
        return f"gefs.{d:%Y%m%d}/{h:02d}/" + (
            f"pgrb2a/gec00.t{h:02d}z.pgrb2af{54 - h:02d}"
            if old
            else f"atmos/pgrb2ap5/gec00.t{h:02d}z.pgrb2a.0p50.f{54 - h:03d}"
        )

    def one(source, day):
        d = day - timedelta(days=1)
        decision = datetime.combine(d, datetime.min.time(), UTC) + timedelta(hours=18)
        bucket = (
            "noaa-nbm-grib2-pds"
            if source in ["NBS", "NBP", "NBM core", "NBM qmd"]
            else "noaa-hrrr-bdp-pds"
            if source == "HRRR"
            else "noaa-gefs-pds"
        )
        # Text/core17 is checked first. The two-hour fallback avoids claiming that
        # a nominal cycle was visible just because its key exists in today's bucket.
        hours = (
            list(range(17, -1, -1))
            if source in ["NBS", "NBM core"]
            else [13, 7, 1]
            if source == "NBP"
            else [6, 0]
            if source == "NBM qmd"
            else [12, 6]
            if source == "HRRR"
            else [12, 6, 0]
        )
        candidates = []
        for h in hours:
            key = keyfor(source, d, h)
            items = lookup(bucket, key)
            if not items:
                continue
            item = items[0]
            lm = datetime.fromisoformat(item["LastModified"])
            cycle = decision.replace(hour=h)
            delay = (lm - cycle).total_seconds()
            row = {
                "source": source,
                "target_date": str(day),
                "cycle_date": str(d),
                "cycle_hour": h,
                "bucket": bucket,
                **item,
                "delay_seconds": delay,
                "availability_status": availability_status(lm, cycle, decision),
            }
            candidates.append(row)
            if lm <= decision:
                return row
        if candidates:
            # Retain an explicit uncertain/late record; never substitute cycle time for
            # availability, and never claim a later upload was an operational delay.
            return candidates[-1]
        return {
            "source": source,
            "target_date": str(day),
            "availability_status": "missing profile object",
        }

    tasks = [
        (src, start + timedelta(days=i))
        for src in ["NBS", "NBP", "NBM core", "NBM qmd", "HRRR", "GEFS"]
        for i in range((end - start).days + 1)
    ]
    rows = []
    with ThreadPoolExecutor(12) as pool:
        futures = {pool.submit(one, *t): t for t in tasks}
        for future in as_completed(futures):
            rows.append(future.result())
            if len(rows) % 1000 == 0:
                print("metadata profiles completed", len(rows), flush=True)
    rows.sort(key=lambda r: (r["source"], r["target_date"]))
    (s.root / "coverage-rows.json").write_text(json.dumps(rows, indent=2))
    summary = {}
    for src in sorted({r["source"] for r in rows}):
        selected = [r for r in rows if r["source"] == src]
        years = {}
        for y in range(2020, 2027):
            rs = [r for r in selected if r["target_date"].startswith(str(y))]
            present = [r for r in rs if "Key" in r]
            trusted = [r["delay_seconds"] for r in present if 0 <= r["delay_seconds"] <= 86400]
            years[y] = {
                "requested": len(rs),
                "missing_profile_objects": sum("Key" not in r for r in rs),
                "reupload_or_uncertain": sum("re-upload" in r["availability_status"] for r in rs),
                "published_after_decision": sum(
                    r["availability_status"] == "published after decision" for r in rs
                ),
                "delay_seconds_median": statistics.median(trusted) if trusted else None,
                "delay_seconds_min": min(trusted) if trusted else None,
                "delay_seconds_max": max(trusted) if trusted else None,
            }
        summary[src] = {
            "first_present_target": next((r["target_date"] for r in selected if "Key" in r), None),
            "first_listed_before_decision_target": next(
                (
                    r["target_date"]
                    for r in selected
                    if r["availability_status"] == "listed before decision"
                ),
                None,
            ),
            "years": years,
        }
    (s.root / "coverage-summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2), flush=True)
    print(s.counts(), flush=True)


if __name__ == "__main__":
    main()
