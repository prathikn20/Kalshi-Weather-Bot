"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from survey_phase3_inputs import NS, Survey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = Survey(args.root)
    nominal = json.loads((s.root / "gefs-ensemble-coverage.json").read_text())
    profiles = {
        r["target_date"]: r
        for r in json.loads((s.root / "coverage-rows.json").read_text())
        if r["source"] == "GEFS"
    }
    bad = [r for r in nominal if r["missing"] or r["published_after_decision"] or r["reuploads"]]

    def member_objects(bucket, prefix, start_after, last_key):
        params = {"list-type": 2, "prefix": prefix, "start-after": start_after, "max-keys": 18}
        objects = []
        while True:
            url = "https://" + bucket + ".s3.amazonaws.com/?" + urlencode(params)
            body = s.fetch(url, max_bytes=100_000)
            tree = ET.fromstring(body)
            page = [
                {k: o.find("s:" + k, NS).text for k in ("Key", "Size", "LastModified")}
                for o in tree.findall("s:Contents", NS)
            ]
            objects += page
            if tree.find("s:IsTruncated", NS).text == "false" or (
                page and page[-1]["Key"] >= last_key + ".idx"
            ):
                break
            params.pop("start-after", None)
            params["continuation-token"] = tree.find("s:NextContinuationToken", NS).text
        return {r["Key"]: r for r in objects}

    def one(record):
        day = date.fromisoformat(record["target_date"])
        d = day - timedelta(days=1)
        old = d < date(2020, 9, 23)
        members = ["gec00"] + [f"gep{i:02d}" for i in range(1, 21 if old else 31)]
        results = []
        hours = [6, 0] if profiles[str(day)].get("cycle_hour", 12) >= 6 else [0]
        for h in hours:
            old = d < date(2020, 9, 23) or (d == date(2020, 9, 23) and h < 12)
            members = ["gec00"] + [f"gep{i:02d}" for i in range(1, 21 if old else 31)]
            base = f"gefs.{d:%Y%m%d}/{h:02d}/" + ("pgrb2a/" if old else "atmos/pgrb2ap5/")
            last = 54 - h
            first = last - 24
            missing = []
            late = []
            reuploaded = []
            checked = 0
            for member in members:
                prefix = base + (
                    f"{member}.t{h:02d}z.pgrb2af" if old else f"{member}.t{h:02d}z.pgrb2a.0p50.f"
                )

                def fmt(lead, legacy=old):
                    return f"{lead:02d}" if legacy else f"{lead:03d}"

                items = member_objects(
                    "noaa-gefs-pds", prefix, prefix + fmt(first - 1), prefix + fmt(last)
                )
                for lead in range(first, last + 1, 6):
                    key = prefix + fmt(lead)
                    item = items.get(key)
                    checked += 1
                    if not item:
                        missing.append(key)
                        continue
                    modified = datetime.fromisoformat(item["LastModified"])
                    cycle = datetime.combine(d, datetime.min.time(), UTC) + timedelta(hours=h)
                    if modified > cycle + timedelta(hours=24):
                        reuploaded.append(key)
                    elif modified > cycle.replace(hour=18):
                        late.append(key)
            result = {
                "cycle_hour": h,
                "objects_checked": checked,
                "missing": missing,
                "late": late,
                "reuploaded": reuploaded,
            }
            results.append(result)
            if not missing and not late and not reuploaded:
                return {
                    "target_date": str(day),
                    "selected_cycle": h,
                    "status": "all member-period files listed before decision",
                    "candidates": results,
                }
        return {
            "target_date": str(day),
            "selected_cycle": None,
            "status": "historical full-ensemble availability unknown",
            "candidates": results,
        }

    results = list(ThreadPoolExecutor(3).map(one, bad))
    (s.root / "gefs-fallback-coverage.json").write_text(json.dumps(results, indent=2))
    print(
        "bad nominal days",
        len(bad),
        "unresolved",
        sum(r["selected_cycle"] is None for r in results),
        s.counts(),
        flush=True,
    )


if __name__ == "__main__":
    main()
