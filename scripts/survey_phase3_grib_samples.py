"""Replay bounded survey evidence; use the same persistent state root."""

import argparse
import csv
import json
import math
from dataclasses import asdict
from pathlib import Path

import grib2io
from pyproj import Proj
from survey_phase3_inputs import Survey

from kwb.parse.ndfd_decode import grid_spec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    s = Survey(args.root)
    indices = json.loads((s.root / "sample-indices.json").read_text())
    inventory = json.loads((s.root / "sample-inventory.json").read_text())
    with (Path(__file__).resolve().parents[1] / "config/nws_stations.csv").open() as stream:
        station = next(row for row in csv.DictReader(stream) if row["station_id"] == "KNYC")
    lat, lon = float(station["latitude"]), float(station["longitude"])
    keys = [
        "shortName",
        "fullName",
        "units",
        "level",
        "leadTime",
        "duration",
        "refDate",
        "validDate",
        "pdtn",
        "gdtn",
        "drtn",
        "percentileValue",
        "statisticalProcess",
        "typeOfDerivedForecast",
        "typeOfGeneratingProcess",
        "typeOfEnsembleForecast",
        "numberOfEnsembleForecasts",
        "perturbationNumber",
        "yearOfEndOfTimePeriod",
        "monthOfEndOfTimePeriod",
        "dayOfEndOfTimePeriod",
        "hourOfEndOfTimePeriod",
    ]

    def metadata(message):
        d = {}
        for key in keys:
            try:
                value = getattr(message, key)
                if hasattr(value, "item"):
                    value = value.item()
                d[key] = value if type(value) in (int, float, str, bool) else str(value)
            except (AttributeError, ValueError, TypeError):
                pass
        g = grid_spec(message)
        d["grid"] = asdict(g)
        if g.template == 30:
            projection = Proj(g.projection)
            x0, y0 = projection(g.first_longitude, g.first_latitude)
            x, y = projection(lon, lat)
            sx = -1 if g.scan_flags[0] else 1
            sy = 1 if g.scan_flags[1] else -1
            fx = (x - x0) / g.dx / sx
            fy = (y - y0) / g.dy / sy
            i, j = math.floor(fx + 0.5), math.floor(fy + 0.5)
            assert (
                i - 0.5 <= fx < i + 0.5
                and j - 0.5 <= fy < j + 0.5
                and 0 <= i < g.nx
                and 0 <= j < g.ny
            )
            clon, clat = projection(x0 + i * g.dx * sx, y0 + j * g.dy * sy, inverse=True)
            cell = {"row": j, "column": i, "centre_latitude": clat, "centre_longitude": clon}
        else:
            fx = ((lon - g.first_longitude) % 360) / g.dx
            sign = 1 if g.scan_flags[1] else -1
            fy = (lat - g.first_latitude) / abs(g.dy) / sign
            i, j = math.floor(fx + 0.5), math.floor(fy + 0.5)
            assert (
                i - 0.5 <= fx < i + 0.5
                and j - 0.5 <= fy < j + 0.5
                and 0 <= i < g.nx
                and 0 <= j < g.ny
            )
            cell = {
                "row": j,
                "column": i,
                "centre_latitude": g.first_latitude + j * abs(g.dy) * sign,
                "centre_longitude": g.first_longitude + i * g.dx,
            }
        d["station_cell"] = cell
        value = float(message.data[int(cell["row"]), int(cell["column"])])
        d["station_point_value"] = value if math.isfinite(value) else None
        d["station_point_missing"] = not math.isfinite(value)
        message.flush_data()
        return d

    def decode(body, *, full=False):
        import hashlib

        path = s.root / "responses" / (hashlib.sha256(body).hexdigest() + ".grib2")
        if not path.exists():
            path.write_bytes(body)
        chosen = []
        with grib2io.open(str(path), save_index=False, use_index=False) as messages:
            for message in messages:
                if not full or (
                    "2 m above ground" in message.level and message.shortName in ["TMP", "TMAX"]
                ):
                    chosen.append({"grib": metadata(message)})
        return chosen

    samples = []
    for item in inventory:
        if "/text/" in item["prefix"]:
            continue
        objs = [r for r in item["objects"] if not r["Key"].endswith(".idx")]
        if not objs:
            continue
        obj = objs[0]
        key = obj["Key"]
        bucket = item["bucket"]
        if key + ".idx" in indices:
            lines = indices[key + ".idx"].splitlines()
            chosen = []
            for i, line in enumerate(lines):
                if bucket == "noaa-nbm-grib2-pds" and "/core/" in key:
                    match = ":TMAX:2 m" in line
                elif "/qmd/" in key:
                    match = (
                        ":TMP:2 m" in line
                        and "max fcst" in line
                        and ("50% level" in line or "10% level" in line or "90% level" in line)
                    )
                elif "hrrr" in bucket:
                    match = ":TMP:2 m" in line
                else:
                    match = ":TMAX:2 m" in line or ":TMP:2 m" in line
                if match:
                    begin = int(line.split(":")[1])
                    end = (
                        int(lines[i + 1].split(":")[1]) - 1
                        if i + 1 < len(lines)
                        else int(obj["Size"]) - 1
                    )
                    body = s.object(
                        bucket, key, byte_range=f"bytes={begin}-{end}", max_bytes=end - begin + 1
                    )
                    decoded = decode(body)
                    assert len(decoded) == 1
                    chosen.append(
                        {
                            "index_line": line,
                            "range": [begin, end],
                            "bytes": len(body),
                            **decoded[0],
                        }
                    )
        else:
            # The pre-v4 master file has no sidecar. One bounded full sample establishes
            # its actual field inventory; a production backfill must budget full masters.
            parts = []
            for begin in range(0, int(obj["Size"]), 8_000_000):
                end = min(int(obj["Size"]) - 1, begin + 7_999_999)
                parts.append(
                    s.object(
                        bucket, key, byte_range=f"bytes={begin}-{end}", max_bytes=end - begin + 1
                    )
                )
            body = b"".join(parts)
            chosen = decode(body, full=True)
        samples.append(
            {
                "bucket": bucket,
                "key": key,
                "size": int(obj["Size"]),
                "last_modified": obj["LastModified"],
                "fields": chosen,
            }
        )
        print(
            key,
            [
                (
                    c["grib"]["shortName"],
                    (c["grib"].get("leadTime"), c["grib"].get("duration")),
                    c["grib"].get("percentileValue"),
                    c["grib"]["station_cell"],
                )
                for c in chosen
            ],
            flush=True,
        )
    (s.root / "grib-samples.json").write_text(json.dumps(samples, indent=2))
    print(s.counts(), flush=True)


if __name__ == "__main__":
    main()
