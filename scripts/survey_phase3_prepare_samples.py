"""Prepare the fixed, bounded multiyear sample inventory and station cards."""

import argparse
import json
from pathlib import Path

from survey_phase3_inputs import Survey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    survey = Survey(args.root)
    inventory, indices = [], {}
    for day in ("20200615", "20230215", "20260915"):
        core = (
            f"blend.{day}/16/grib2/blend.t16z.master.f032.co.grib2"
            if day < "20200929"
            else f"blend.{day}/16/core/blend.t16z.core.f032.co.grib2"
        )
        lead = "36" if day < "20201202" else "41"
        gefs = (
            f"gefs.{day}/12/pgrb2a/gec00.t12z.pgrb2af42"
            if day < "20200923"
            else f"gefs.{day}/12/atmos/pgrb2ap5/gec00.t12z.pgrb2a.0p50.f042"
        )
        for bucket, key in (
            ("noaa-nbm-grib2-pds", core),
            ("noaa-hrrr-bdp-pds", f"hrrr.{day}/conus/hrrr.t12z.wrfsfcf{lead}.grib2"),
            ("noaa-gefs-pds", gefs),
        ):
            inventory.append({"bucket": bucket, "prefix": key, **survey.listing(bucket, key)})
        for product, hour in (("nbs", "16" if day == "20200615" else "17"), ("nbp", "13")):
            key = f"blend.{day}/{hour}/text/blend_{product}tx.t{hour}z"
            objects = survey.listing("noaa-nbm-grib2-pds", key)["objects"]
            obj = next(row for row in objects if row["Key"] == key)
            body = survey.object("noaa-nbm-grib2-pds", key, max_bytes=int(obj["Size"]))
            lines = body.decode().splitlines()
            begin = next(i for i, line in enumerate(lines) if line.startswith(" KNYC "))
            end = next(
                (i for i in range(begin + 1, len(lines)) if " NBM V" in lines[i]), len(lines)
            )
            (args.root / f"{day}-{product}{hour}-KNYC.txt").write_text(
                "\n".join(lines[begin:end]) + "\n"
            )
    for day in ("20210115", "20240615", "20260915"):
        key = f"blend.{day}/06/qmd/blend.t06z.qmd.f048.co.grib2"
        inventory.append(
            {
                "bucket": "noaa-nbm-grib2-pds",
                "prefix": key,
                **survey.listing("noaa-nbm-grib2-pds", key),
            }
        )
    for entry in inventory:
        for obj in entry["objects"]:
            if obj["Key"].endswith(".idx"):
                indices[obj["Key"]] = survey.object(
                    entry["bucket"], obj["Key"], max_bytes=int(obj["Size"])
                ).decode()
    (args.root / "sample-inventory.json").write_text(json.dumps(inventory, indent=2))
    (args.root / "sample-indices.json").write_text(json.dumps(indices, indent=2))
    print(json.dumps(survey.counts(), indent=2))


if __name__ == "__main__":
    main()
