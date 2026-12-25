"""Archive station cards from public NBM hourly text (NBH) objects by byte range.

Objects: https://registry.opendata.aws/noaa-nbm/ (blend.YYYYMMDD/HH/text/blend_nbhtx.tHHz)
S3 Range and If-Match: https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html

An object is about 28 MB and a card about 3 KB. Objects of one size share one layout,
so a card is requested at the offset known for that size. An unknown layout costs one
whole-object read. That read only finds offsets; the card is then requested and
archived like any other.
"""

import argparse
import base64
import gzip
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from kwb.parse.nbh_text import available_at, card_offsets, isolate_card
from kwb.schemas import nbh_key
from kwb.stations import climate_bounds, configured

BASE = "https://noaa-nbm-grib2-pds.s3.amazonaws.com/"
WINDOW = 4000  # Bytes: one card, plus the header that proves the card is complete.
MARGIN = 60
DECISION_HOURS = (9, 12, 15)
# Uploads finish about an hour after a cycle, so the previous hour's is never usable.
CYCLE_LAGS = (2, 3, 4)


class Missing(Exception):
    """The object does not exist."""


class PastEnd(Exception):
    """The range starts after the object's last byte; holds the object's size."""


def _actual_size(body):
    """S3 states the object's size in the body of a 416 reply, not in a header."""
    found = re.search(rb"<ActualObjectSize>(\d+)</ActualObjectSize>", body)
    if found is None:
        raise ValueError(f"HTTP 416 without an object size: {body[:200]!r}")
    return int(found[1])


class NBHCollector:
    def __init__(self, raw_root, *, open_url=urlopen, sleep=time.sleep):
        self.raw_root = Path(raw_root)
        self.open_url, self.sleep = open_url, sleep
        self.layouts, self.latest_size, self.lock = {}, None, threading.Lock()

    def _get(self, key, byte_range=None):
        headers = {"User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"}
        if byte_range:
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
        for attempt in range(6):
            requested = datetime.now(UTC)
            try:
                with self.open_url(Request(BASE + key, headers=headers), timeout=60) as response:
                    body, status = response.read(), response.status
                    metadata = {k.lower(): v for k, v in response.headers.items()}
                if status != (206 if byte_range else 200):
                    raise ValueError(f"{key}: unexpected HTTP {status}")
                return {
                    "key": key,
                    "range": byte_range,
                    "status": status,
                    "requested_at": requested.isoformat(),
                    "received_at": datetime.now(UTC).isoformat(),
                    "headers": metadata,
                    "body_base64": base64.b64encode(body).decode(),
                }
            except HTTPError as error:
                if error.code == 404:
                    raise Missing(key) from error
                if error.code == 416:
                    raise PastEnd(_actual_size(error.read())) from error
                if error.code < 500 or attempt == 5:
                    raise
            except (OSError, HTTPException):
                if attempt == 5:
                    raise
            self.sleep(2**attempt)
        raise AssertionError("Unreachable retry state")

    def card(self, cycle, station):
        """Return the response holding one complete station card."""
        key = nbh_key(cycle)
        size = self.latest_size
        tried = set()
        while True:
            offset = self.layouts.get(size, {}).get(station)
            if offset is None or size in tried:
                size = self._locate(key)
                offset = self.layouts[size].get(station)
                if offset is None:
                    raise Missing(f"{key}: no {station} card")
                if (size, "located") in tried:
                    raise ValueError(f"{key}: located {station} card is not where it was found")
                tried.add((size, "located"))
            tried.add(size)
            start = max(0, offset - MARGIN)
            try:
                response = self._get(key, (start, start + WINDOW - 1))
            except PastEnd as error:
                size = error.args[0]
                continue
            if isolate_card(base64.b64decode(response["body_base64"]), station) is not None:
                self.latest_size = size
                return response
            # The object's size identifies its layout, and every range reply states it.
            size = int(response["headers"]["content-range"].partition("/")[2])

    def _locate(self, key):
        """Read one whole object to learn where every station's card starts."""
        with self.lock:
            body = base64.b64decode(self._get(key)["body_base64"])
            found = card_offsets(body)
            self.layouts[len(body)] = {s: found[s] for s in configured() if s in found}
            return len(body)

    def collect_day(self, day: date) -> Path:
        """Archive the newest card visible at each decision time, for every station."""
        path = self.raw_root / f"{day.isoformat()}.jsonl.gz"
        if path.exists():
            return path
        records = {}
        for station in sorted(configured()):
            start, _end = climate_bounds(station, day)
            for hour in DECISION_HOURS:
                decision = start + timedelta(hours=hour)
                for lag in CYCLE_LAGS:
                    cycle = decision - timedelta(hours=lag)
                    identity = (cycle, station)
                    if identity not in records:
                        try:
                            records[identity] = {
                                "station": station,
                                "response": self.card(cycle, station),
                            }
                        except Missing as error:
                            records[identity] = {
                                "station": station,
                                "key": nbh_key(cycle),
                                "missing": str(error),
                            }
                    if self._visible(records[identity], decision):
                        break
        self.raw_root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".partial")
        with temporary.open("wb") as stream:
            lines = [json.dumps(records[k], sort_keys=True) for k in sorted(records)]
            stream.write(gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        return path

    @staticmethod
    def _visible(record, decision):
        return "response" in record and available_at(record["response"]) <= decision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 10, 1))
    parser.add_argument("--end", type=date.fromisoformat, required=True, help="inclusive")
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    collector = NBHCollector(args.raw_root)
    days = [args.start + timedelta(days=i) for i in range((args.end - args.start).days + 1)]
    collector.collect_day(days[0])  # Learn the first offsets once, not once per worker.
    with ThreadPoolExecutor(args.workers) as pool:
        for index, path in enumerate(pool.map(collector.collect_day, days), start=1):
            if index % 50 == 0 or index == len(days):
                print(index, path, flush=True)


if __name__ == "__main__":
    main()
