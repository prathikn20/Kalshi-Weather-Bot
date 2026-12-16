"""Freeze a complete NOAA inventory and enforce the pre-download byte cap."""

import argparse
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from kwb.collectors.ndfd import BASE_URL, NS, parse_listing
from kwb.collectors.ndfd_cache import NDFDCache
from kwb.parse.ndfd import ObjectInfo, select_objects
from kwb.store import atomic_json

CAP_BYTES = 100_000_000_000


class SurveyCapExceeded(ValueError):
    pass


def enforce_cap(report: dict) -> None:
    if not report["complete"]:
        raise ValueError("Incomplete survey cannot authorize GRIB downloads")
    if report["total_bytes"] > CAP_BYTES:
        raise SurveyCapExceeded(f"Survey exceeds {CAP_BYTES} bytes: {report['total_bytes']}")


def survey(cache, start: date, end: date, snapshot: str, *, progress=None) -> dict:
    if start > end:
        raise ValueError("Survey start is after end")
    objects = []
    excluded = defaultdict(int)
    # Year prefixes reduce LIST requests; all pages are preserved by the same cache.
    for year in range(start.year, end.year + 1):
        prefix = f"wmo/maxt/{year}/"
        params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        tokens = set()
        seen = set()
        page_count = 0
        while True:
            body = cache.cached_response(
                BASE_URL + "?" + urlencode(params), cache.root / "listings" / snapshot
            )
            listing = parse_listing(body, prefix, datetime.now(UTC))
            page = []
            for item in ET.fromstring(body).findall(NS + "Contents"):

                def required(name, element=item):
                    fields = element.findall(NS + name)
                    if len(fields) != 1 or not fields[0].text:
                        raise ValueError(f"Invalid listing {name}")
                    return fields[0].text

                obj = ObjectInfo(required("Key"), int(required("Size")), required("ETag"))
                if obj.size <= 0 or obj.key in seen:
                    raise ValueError(f"Invalid or repeated object: {obj.key}")
                seen.add(obj.key)
                parts = obj.key.split("/")
                day = date(int(parts[2]), int(parts[3]), int(parts[4]))
                if start <= day <= end:
                    if obj.key.endswith(".aux.xml"):
                        select_objects(
                            [ObjectInfo(obj.key.removesuffix(".aux.xml"), obj.size, obj.etag)]
                        )
                        excluded["auxiliary_xml_sidecars"] += 1
                    else:
                        page.append(obj)
            selection = select_objects(page)
            for obj in selection.selected:
                if obj.key.rsplit("/", 1)[-1].startswith("YGUZ98_"):
                    objects.append(obj)
                else:
                    excluded["days_4_7"] += 1
            for reason, count in selection.excluded.items():
                excluded[reason] += count
            page_count += 1
            if progress:
                progress(
                    {
                        "year": year,
                        "pages": page_count,
                        "selected_objects": len(objects),
                        "selected_bytes": sum(o.size for o in objects),
                    }
                )
            token = listing.next_token
            if token is None:
                break
            if token in tokens:
                raise ValueError("Repeated continuation token")
            tokens.add(token)
            params["continuation-token"] = token
    objects.sort(key=lambda o: (o.filename_time, o.key))
    years = {str(y): {"objects": 0, "bytes": 0} for y in range(start.year, end.year + 1)}
    gaps = []
    previous = datetime.combine(start, datetime.min.time(), tzinfo=UTC)
    previous_key = None
    for obj in objects:
        year = years[str(obj.filename_time.year)]
        year["objects"] += 1
        year["bytes"] += obj.size
        if obj.filename_time - previous > timedelta(hours=6):
            gaps.append(
                {
                    "start": previous.isoformat(),
                    "end": obj.filename_time.isoformat(),
                    "seconds": (obj.filename_time - previous).total_seconds(),
                    "previous_key": previous_key,
                    "next_key": obj.key,
                }
            )
        previous, previous_key = obj.filename_time, obj.key
    finish = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    if finish - previous > timedelta(hours=6):
        gaps.append(
            {
                "start": previous.isoformat(),
                "end": finish.isoformat(),
                "seconds": (finish - previous).total_seconds(),
                "previous_key": previous_key,
                "next_key": None,
            }
        )
    return {
        "version": 1,
        "complete": True,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "snapshot": snapshot,
        "cap_bytes": CAP_BYTES,
        "total_objects": len(objects),
        "total_bytes": sum(o.size for o in objects),
        "by_year": years,
        "gaps_over_six_hours": gaps,
        "excluded": dict(excluded),
        "objects": [{"key": o.key, "size": o.size, "etag": o.etag} for o in objects],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 4, 16))
    parser.add_argument(
        "--end", type=date.fromisoformat, default=datetime.now(UTC).date() - timedelta(days=1)
    )
    parser.add_argument("--snapshot", required=True)
    args = parser.parse_args()
    cache = NDFDCache(args.cache)
    try:
        report = survey(
            cache, args.start, args.end, args.snapshot, progress=lambda row: print(row, flush=True)
        )
        atomic_json(args.report, report)
        print(
            {k: v for k, v in report.items() if k not in ("objects", "gaps_over_six_hours")},
            flush=True,
        )
        enforce_cap(report)
    finally:
        cache.close()


if __name__ == "__main__":
    main()
