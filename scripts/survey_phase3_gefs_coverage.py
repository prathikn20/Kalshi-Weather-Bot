"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from survey_phase3_inputs import Survey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = Survey(args.root)
    start, end = date(2020, 4, 16), date(2026, 12, 14)

    def one(day):
        d = day - timedelta(days=1)
        old = d < date(2020, 9, 23)
        members = ["gec00"] + [f"gep{i:02d}" for i in range(1, 21 if old else 31)]
        prefix = f"gefs.{d:%Y%m%d}/12/" + ("pgrb2a/" if old else "atmos/pgrb2ap5/")
        objects = s.listing("noaa-gefs-pds", prefix)["objects"]
        by_key = {r["Key"]: r for r in objects}
        missing = []
        late = []
        reuploads = []
        selected = []
        for member in members:
            for lead in [18, 24, 30, 36, 42]:
                key = prefix + (
                    f"{member}.t12z.pgrb2af{lead:02d}"
                    if old
                    else f"{member}.t12z.pgrb2a.0p50.f{lead:03d}"
                )
                r = by_key.get(key)
                if not r:
                    missing.append(key)
                    continue
                selected.append(r)
                delay = (
                    datetime.fromisoformat(r["LastModified"])
                    - datetime.combine(d, datetime.min.time(), UTC)
                    - timedelta(hours=12)
                ).total_seconds()
                if delay > 86400:
                    reuploads.append(key)
                elif delay > 6 * 3600:
                    late.append(key)
        return {
            "target_date": str(day),
            "members": len(members),
            "required_member_period_objects": len(members) * 5,
            "present": len(selected),
            "missing": missing,
            "published_after_decision": late,
            "reuploads": reuploads,
            "selected_grib_bytes": sum(int(r["Size"]) for r in selected),
            "listing_objects": len(objects),
        }

    rows = []
    errors = []
    with ThreadPoolExecutor(6) as pool:
        futures = {
            pool.submit(one, start + timedelta(days=i)): start + timedelta(days=i)
            for i in range((end - start).days + 1)
        }
        for future in as_completed(futures):
            try:
                rows.append(future.result())
            except Exception as error:
                errors.append({"target_date": str(futures[future]), "error": str(error)})
                continue
            if len(rows) % 100 == 0:
                print("ensemble days checked", len(rows), s.counts(), flush=True)
    (s.root / "gefs-ensemble-errors.json").write_text(json.dumps(errors, indent=2))
    rows.sort(key=lambda r: r["target_date"])
    (s.root / "gefs-ensemble-coverage.json").write_text(json.dumps(rows, indent=2))
    summary = {}
    for y in range(2020, 2027):
        r = [a for a in rows if a["target_date"].startswith(str(y))]
        summary[y] = {
            "days": len(r),
            "incomplete_member_period_days": sum(bool(a["missing"]) for a in r),
            "late_days": sum(bool(a["published_after_decision"]) for a in r),
            "reupload_days": sum(bool(a["reuploads"]) for a in r),
            "missing_objects": sum(len(a["missing"]) for a in r),
        }
    (s.root / "gefs-ensemble-summary.json").write_text(json.dumps(summary, indent=2))
    print(summary, s.counts(), flush=True)

    assert not errors, errors


if __name__ == "__main__":
    main()
