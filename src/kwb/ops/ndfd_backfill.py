"""Project and run the bounded D-1 18:00 UTC KNYC NDFD backfill."""

import argparse
import csv
import hashlib
import json
import time
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kwb.collectors.ndfd_cache import NDFDCache
from kwb.ops.ndfd_point_check import load_stations
from kwb.ops.ndfd_survey import enforce_cap
from kwb.parse.ndfd import (
    Cell,
    MaxTPeriod,
    NoQualifyingIssuance,
    ObjectInfo,
    PointForecast,
    period_for_day,
    select_forecast,
)
from kwb.parse.ndfd_decode import decode_grib
from kwb.schemas import NWSForecast
from kwb.store import Store, atomic_json


def decision_time(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC) - timedelta(hours=6)


def project(objects, start: date, end: date, lag_seconds: int = 900) -> dict:
    if start > end or lag_seconds < 0:
        raise ValueError("Invalid projection interval or lag")
    ordered = sorted(objects, key=lambda o: (o.filename_time, o.key))
    if any(not o.key.rsplit("/", 1)[-1].startswith("YGUZ98_KWBN_") for o in ordered):
        raise ValueError("Only CONUS YGUZ98 objects may enter this projection")
    if len({o.key for o in ordered}) != len(ordered):
        raise ValueError("Duplicate projected object")
    times = [o.filename_time for o in ordered]
    selected, days = {}, []
    day = start
    while day <= end:
        as_of = decision_time(day)
        index = bisect_right(times, as_of - timedelta(seconds=lag_seconds))
        candidates = list(reversed(ordered[max(0, index - 3) : index]))
        days.append(
            {
                "day": day.isoformat(),
                "as_of": as_of.isoformat(),
                "candidates": [o.key for o in candidates],
            }
        )
        selected.update({o.key: o for o in candidates})
        day += timedelta(days=1)
    first = {r["candidates"][0] for r in days if r["candidates"]}
    return {
        "version": 1,
        "complete": True,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "lag_seconds": lag_seconds,
        "total_objects": len(selected),
        "total_bytes": sum(o.size for o in selected.values()),
        "first_candidate_objects": len(first),
        "first_candidate_bytes": sum(selected[k].size for k in first),
        "projection": "upper bound: union of all three permitted candidates per day",
        "days": days,
        "objects": [
            {"key": o.key, "size": o.size, "etag": o.etag}
            for o in sorted(selected.values(), key=lambda o: o.key)
        ],
    }


def point_records(rows, station, obj):
    return tuple(
        PointForecast(
            station,
            obj,
            MaxTPeriod(r.period_start, r.period_end),
            Cell(r.cell_row, r.cell_column, r.cell_centre_latitude, r.cell_centre_longitude),
            r.kelvin,
            r.fahrenheit,
            r.native_fahrenheit,
            r.packing_quantum_k,
            r.available_at,
        )
        for r in rows
    )


def stored_rows(points, lag_seconds, report_path, report_sha, object_sha):
    rows = []
    for point in points:
        target = (
            point.period.start + point.station.standard_offset(point.period.start.year)
        ).date()
        period_for_day([p.period for p in points], point.station, target)
        rows.append(
            NWSForecast(
                station=point.station.station,
                key=point.obj.key,
                target_date=target,
                filename_time=point.obj.filename_time,
                available_at=point.available_at,
                lag_seconds=lag_seconds,
                lag_report=str(report_path.resolve()),
                lag_report_sha256=report_sha,
                period_start=point.period.start,
                period_end=point.period.end,
                kelvin=point.kelvin,
                fahrenheit=point.fahrenheit,
                native_fahrenheit=point.native_fahrenheit,
                packing_quantum_k=point.packing_quantum_k,
                cell_row=point.cell.row,
                cell_column=point.cell.column,
                cell_centre_latitude=point.cell.centre_latitude,
                cell_centre_longitude=point.cell.centre_longitude,
                object_sha256=object_sha,
            )
        )
    if not rows:
        raise ValueError("Object contains no MaxT periods")
    return rows


def run_backfill(projection, cache, store, report_path, *, progress=None, checkpoint_path=None):
    enforce_cap(projection)
    evidence = report_path.read_bytes()
    measurement = json.loads(evidence)
    if not measurement["gate_passed"] or measurement["lag_seconds"] != projection["lag_seconds"]:
        raise ValueError("Projection lag does not match approved measurement")
    lag_seconds = measurement["lag_seconds"]
    lag = timedelta(seconds=lag_seconds)
    report_sha = hashlib.sha256(evidence).hexdigest()
    station = next(s for s in load_stations() if s.station == "KNYC")
    objects = {o["key"]: ObjectInfo(**o) for o in projection["objects"]}
    prior = {}
    for row in store.get_forecasts("KNYC", datetime.now(UTC)):
        prior.setdefault(row.key, []).append(row)
    reused = 0
    decoded, failures, days, timings = {}, [], [], []

    def snapshot():
        return {
            "version": 1,
            "projection_objects": projection["total_objects"],
            "projection_bytes": projection["total_bytes"],
            "processed_objects": len(decoded),
            "reused_objects": reused,
            "successful_objects": sum(p is not None for p in decoded.values()),
            "failed_objects": len(failures),
            "selected_days": sum(r["status"] == "selected" for r in days),
            "uncovered_days": sum(r["status"] != "selected" for r in days),
            "object_failures": failures,
            "days": days,
            "object_seconds": timings,
        }

    for item in projection["days"]:
        day = date.fromisoformat(item["day"])
        as_of = datetime.fromisoformat(item["as_of"])
        attempts = []
        selected = None
        for key in item["candidates"]:
            obj = objects[key]
            attempts.append(key)
            if key not in decoded:
                started = time.monotonic()
                try:
                    path = cache.fetch_object(obj)
                    object_sha = hashlib.file_digest(path.open("rb"), "sha256").hexdigest()
                    previous = prior.get(key)
                    if previous:
                        if any(
                            r.object_sha256 != object_sha
                            or r.lag_seconds != lag_seconds
                            or r.lag_report_sha256 != report_sha
                            for r in previous
                        ):
                            raise ValueError("Stored object differs from cache or lag measurement")
                        points = point_records(previous, station, obj)
                        rows = previous
                        reused += 1
                    else:
                        points = tuple(decode_grib(path, obj, [station], lag=lag))
                        rows = stored_rows(points, lag_seconds, report_path, report_sha, object_sha)
                except Exception as exc:
                    failures.append(
                        {
                            "key": key,
                            "reason": f"{type(exc).__name__}: {exc}",
                            "evidence": {
                                "size": obj.size,
                                "etag": obj.etag,
                                "cache_root": str(cache.root),
                            },
                        }
                    )
                    decoded[key] = None
                else:
                    # Publication errors stop rather than masquerading as source coverage gaps.
                    store.publish_forecasts(rows)
                    decoded[key] = points
                timings.append(time.monotonic() - started)
            if decoded[key] is None:
                break
            try:
                selected = select_forecast(decoded[key], "KNYC", day, as_of, lag=lag)
            except NoQualifyingIssuance:
                continue
            break
        result = {
            "day": item["day"],
            "as_of": item["as_of"],
            "attempted": attempts,
            "key": selected.obj.key if selected else None,
            "native_fahrenheit": selected.native_fahrenheit if selected else None,
            "fahrenheit": selected.fahrenheit if selected else None,
            "status": "selected" if selected else "uncovered",
            "reason": None
            if selected
            else (
                "object fetch or decode failed"
                if attempts and decoded[attempts[-1]] is None
                else "no qualifying period in at most three eligible candidates"
            ),
        }
        days.append(result)
        if checkpoint_path:
            atomic_json(checkpoint_path, snapshot())
        if progress:
            progress(result)
    return snapshot()


def load_exceptions(path: Path) -> list[dict]:
    """Planning owns this list; evidence is retained outside the public repository."""
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ["climate_date", "key", "reason", "evidence"]:
            raise ValueError("Invalid NDFD exception columns")
        rows = list(reader)
    seen = set()
    for row in rows:
        if set(row) != {"climate_date", "key", "reason", "evidence"} or any(
            v is None for v in row.values()
        ):
            raise ValueError("Malformed NDFD exception row")
        day = date.fromisoformat(row["climate_date"])
        if day.isoformat() != row["climate_date"] or day in seen:
            raise ValueError("Noncanonical or duplicate exception climate date")
        seen.add(day)
        if not row["reason"].strip() or not row["evidence"].strip():
            raise ValueError("Exception requires a reason and evidence")
        if row["key"]:
            obj = ObjectInfo(row["key"], 1, "exception validation")
            if not obj.key.startswith("wmo/maxt/") or not obj.key.rsplit("/", 1)[-1].startswith(
                "YGUZ98_KWBN_"
            ):
                raise ValueError("Exception key must be a CONUS YGUZ98 object")
            _ = obj.filename_time
    return rows


def exception_status(report: dict, exceptions: list[dict]) -> dict:
    """Match exact failure identities; only evaluated dates can make a list entry stale."""
    evaluated = {r["day"] for r in report["days"]}
    expected = {
        (r["climate_date"], r["key"] or None): r
        for r in exceptions
        if r["climate_date"] in evaluated
    }
    matched, unlisted = [], []
    for row in report["days"]:
        if row["status"] == "selected":
            continue
        key = row["attempted"][-1] if row["attempted"] else None
        identity = (row["day"], key)
        failure = {"climate_date": row["day"], "key": key, "reason": row["reason"]}
        if identity in expected:
            matched.append(failure)
        else:
            unlisted.append(failure)
    observed = {(r["climate_date"], r["key"]) for r in matched}
    stale = [row for identity, row in expected.items() if identity not in observed]
    matched_keys = {r["key"] for r in matched if r["key"] is not None}
    unlisted_objects = [r for r in report["object_failures"] if r["key"] not in matched_keys]
    return {
        "matched_exceptions": matched,
        "unlisted_failures": unlisted,
        "unlisted_object_failures": unlisted_objects,
        "stale_exceptions": stale,
        "exceptions_outside_run": [r for r in exceptions if r["climate_date"] not in evaluated],
        "exit_code": int(bool(unlisted or unlisted_objects or stale)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--lag-report", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 4, 16))
    parser.add_argument(
        "--end", type=date.fromisoformat, default=datetime.now(UTC).date() - timedelta(days=1)
    )
    parser.add_argument("--project-only", action="store_true")
    parser.add_argument(
        "--exceptions", type=Path, default=Path("config/ndfd_backfill_exceptions.csv")
    )
    args = parser.parse_args()
    inventory = json.loads(args.inventory.read_text())
    if (
        not inventory["complete"]
        or args.start < date.fromisoformat(inventory["start"])
        or args.end > date.fromisoformat(inventory["end"])
    ):
        raise ValueError("Inventory does not cover requested dates; refresh listings first")
    lag_report = json.loads(args.lag_report.read_text())
    if not lag_report["gate_passed"] or lag_report["lag_seconds"] != 900:
        raise ValueError("Expected approved L=900 seconds")
    projection = project(
        [ObjectInfo(**o) for o in inventory["objects"]],
        args.start,
        args.end,
        lag_report["lag_seconds"],
    )
    atomic_json(args.output / "projection.json", projection)
    print({k: v for k, v in projection.items() if k not in ("days", "objects")}, flush=True)
    enforce_cap(projection)
    if args.project_only:
        return 0
    exceptions = load_exceptions(args.exceptions)
    cache = NDFDCache(args.cache)
    try:
        report = run_backfill(
            projection,
            cache,
            Store(args.store),
            args.lag_report,
            progress=lambda r: print(r, flush=True),
            checkpoint_path=args.output / "coverage.json",
        )
        report.update(exception_status(report, exceptions))
        atomic_json(args.output / "coverage.json", report)
        print(
            {
                k: v
                for k, v in report.items()
                if k not in ("days", "object_failures", "object_seconds")
            },
            flush=True,
        )
        return report["exit_code"]
    finally:
        cache.close()


if __name__ == "__main__":
    raise SystemExit(main())
