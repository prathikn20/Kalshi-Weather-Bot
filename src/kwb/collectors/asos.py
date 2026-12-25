"""Archive IEM ASOS METAR responses, one station and UTC year at a time.

Provider: https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?help
No numeric quota is documented. The server answers rapid requests with "slow down",
so requests start at least 6 s apart and a refusal waits a minute or more.
"""

import argparse
import fcntl
import gzip
import json
import logging
import os
import time
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from kwb.collectors.raw import body_fields
from kwb.stations import configured, get_station
from kwb.store import atomic_json, read_envelopes

LOGGER = logging.getLogger(__name__)
URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
HEADER = "station,valid,tmpf,metar"
SPACING = 6.0
MAX_ATTEMPTS = 4
RETRY_BACKOFF = 60.0  # Seconds; doubles after each failed attempt.


def request_params(station: str, start: date, end: date) -> dict:
    """Routine (3) and special (4) reports with start <= valid date < end, in UTC."""
    get_station(station)
    return {
        "station": station.removeprefix("K"),
        "data": ["tmpf", "metar"],
        "year1": start.year,
        "month1": start.month,
        "day1": start.day,
        "year2": end.year,
        "month2": end.month,
        "day2": end.day,
        "tz": "Etc/UTC",
        "format": "onlycomma",
        "latlon": "no",
        "missing": "M",
        "direct": "no",
        "report_type": ["3", "4"],
    }


def year_ranges(start: date, end: date) -> list[tuple[date, date]]:
    """Split the half-open range [start, end) at UTC New Year."""
    if start >= end:
        raise ValueError("Observation range is empty")
    edges = [start, *(date(y, 1, 1) for y in range(start.year + 1, end.year + 1)), end]
    edges = sorted(set(edges))
    return list(zip(edges[:-1], edges[1:], strict=True))


class AsosCollector:
    def __init__(
        self, raw_root, *, open_url=urlopen, now=lambda: datetime.now(UTC), sleep=time.sleep
    ):
        self.raw_root = Path(raw_root)
        self.open_url, self.now, self.sleep = open_url, now, sleep

    def collect(self, station: str, start: date, end: date) -> list[Path]:
        if end > self.now().date():
            raise ValueError("Only complete UTC days can be archived")
        self.raw_root.mkdir(parents=True, exist_ok=True)
        with (self.raw_root / ".collection.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            completed = self._completed()
            paths = []
            for first, last in year_ranges(start, end):
                params = request_params(station, first, last)
                known = completed.get(json.dumps(params, sort_keys=True))
                paths.append(known or self._fetch(params))
            return paths

    def _completed(self) -> dict[str, Path]:
        raw, _ = read_envelopes(sorted(self.raw_root.glob("*/*.json.gz")), source="iem_asos")
        return {
            json.dumps(row.envelope.request_params, sort_keys=True): Path(row.locator)
            for row in raw
            if row.envelope.http_status == 200 and row.envelope.body.startswith(HEADER)
        }

    def _fetch(self, params: dict) -> Path:
        for attempt in range(MAX_ATTEMPTS):
            requested = self._reserve_request()
            try:
                received, status, body = self._request(params)
            except (OSError, HTTPException) as error:
                failure, retryable = f"{type(error).__name__}: {error}", True
            else:
                path = self._archive(params, requested, received, status, body)
                if status == 200 and body.startswith(HEADER.encode()):
                    return path
                failure = f"{path}: HTTP {status}, not an observation table"
                refused = b"slow down" in body[:200]
                retryable = refused or status in (408, 429) or 500 <= status < 600
            if not retryable or attempt + 1 == MAX_ATTEMPTS:
                raise ValueError(failure)
            LOGGER.warning("Attempt %d failed: %s", attempt + 1, failure)
            self.sleep(RETRY_BACKOFF * 2**attempt)
        raise AssertionError("Unreachable retry state")

    def _reserve_request(self) -> datetime:
        clock = self.raw_root / ".last_request.json"
        if clock.exists():
            last = datetime.fromisoformat(json.loads(clock.read_text())["requested_at"])
            self.sleep(max(0, SPACING - (self.now() - last).total_seconds()))
        requested = self.now()
        atomic_json(clock, {"requested_at": requested.isoformat()})
        return requested

    def _request(self, params: dict) -> tuple[datetime, int, bytes]:
        request = Request(
            URL + "?" + urlencode(params, doseq=True),
            headers={"User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"},
        )
        try:
            response = self.open_url(request, timeout=180)
        except HTTPError as error:
            response = error
        with response:
            body, status = response.read(), response.status
        return self.now(), status, body

    def _archive(self, params, requested, received, status, body) -> Path:
        envelope = {
            "request_url": URL,
            "request_params": params,
            "http_status": status,
            "requested_at": requested.isoformat(),
            "received_at": received.isoformat(),
            **body_fields(body),
        }
        directory = self.raw_root / received.date().isoformat()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
        temporary = path.with_suffix(".partial")
        with temporary.open("xb") as stream:
            stream.write(gzip.compress(json.dumps(envelope).encode()))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        temporary.unlink()
        return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--station", action="append", choices=sorted(configured()))
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 9, 30))
    parser.add_argument(
        "--end",
        type=date.fromisoformat,
        default=datetime.now(UTC).date() - timedelta(days=1),
        help="exclusive UTC date",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    collector = AsosCollector(args.raw_root)
    for station in args.station or sorted(configured()):
        for path in collector.collect(station, args.start, args.end):
            print(station, path, flush=True)


if __name__ == "__main__":
    main()
