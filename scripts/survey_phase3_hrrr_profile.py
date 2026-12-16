"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from survey_phase3_inputs import NS, Survey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = Survey(args.root)
    profiles = [
        r
        for r in json.loads((s.root / "coverage-rows.json").read_text())
        if r["source"] == "HRRR" and "Key" in r
    ]

    def one(r):
        day = date.fromisoformat(r["target_date"])
        d = day - timedelta(days=1)
        hour = r["cycle_hour"]
        prefix = f"hrrr.{d:%Y%m%d}/conus/hrrr.t{hour:02d}z.wrfsfcf"
        url = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com/?" + urlencode(
            {"list-type": 2, "prefix": prefix, "delimiter": ".", "max-keys": 1000}
        )
        body = s.fetch(url, max_bytes=100_000)
        tree = ET.fromstring(body)
        assert tree.find("s:IsTruncated", NS).text == "false"
        prefixes = {p.find("s:Prefix", NS).text for p in tree.findall("s:CommonPrefixes", NS)}
        required = [prefix + f"{lead:02d}." for lead in range(29 - hour, 54 - hour)]
        return {
            "target_date": str(day),
            "cycle_hour": hour,
            "missing_hour_prefixes": [k for k in required if k not in prefixes],
            "bytes": len(body),
        }

    rows = []
    errors = []
    with ThreadPoolExecutor(4) as pool:
        futures = {pool.submit(one, r): r for r in profiles}
        for f in as_completed(futures):
            try:
                rows.append(f.result())
            except Exception as e:
                errors.append({"target_date": futures[f]["target_date"], "error": str(e)})
    rows.sort(key=lambda r: r["target_date"])
    (s.root / "hrrr-profile-coverage.json").write_text(json.dumps(rows, indent=2))
    (s.root / "hrrr-profile-errors.json").write_text(json.dumps(errors, indent=2))
    print(
        "Profiles",
        len(rows),
        "incomplete",
        sum(bool(r["missing_hour_prefixes"]) for r in rows),
        "errors",
        errors,
        "bodies",
        sum(r["bytes"] for r in rows),
        s.counts(),
        flush=True,
    )
    assert not errors


if __name__ == "__main__":
    main()
