"""Archive IEM annual CLI responses without interpreting their bodies.

Provider: https://mesonet.agron.iastate.edu/json/cli.py?help
No numeric public quota is documented; requests are conservatively spaced 1 s.
Network failures, HTTP 408/429 and 5xx get up to three attempts, 5 s then 10 s apart.
"""

import argparse
import fcntl
import gzip
import json
import logging
import os
import time
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from kwb.collectors.raw import body_fields
from kwb.ops.download_budget import TaskDiskBudget
from kwb.store import atomic_json, read_envelopes

LOGGER = logging.getLogger(__name__)
URL = "https://mesonet.agron.iastate.edu/json/cli.py"
MAX_ATTEMPTS = 3
RETRY_BACKOFF = 5.0  # Seconds; doubles after each failed attempt.


class ClimateCollector:
    def __init__(
        self, raw_root, *, open_url=urlopen, now=lambda: datetime.now(UTC), sleep=time.sleep
    ):
        self.raw_root = Path(raw_root)
        self.open_url, self.now, self.sleep = open_url, now, sleep
        self.budget = TaskDiskBudget.from_environment()

    def collect(self, station, years):
        self.raw_root.mkdir(parents=True, exist_ok=True)
        with (self.raw_root / ".collection.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._collect(station, years)

    def _collect(self, station, years):
        raw, _ = read_envelopes(sorted(self.raw_root.glob("*/*.json.gz")), source="iem_cli")
        completed = {}
        for row in raw:
            env = row.envelope
            if env.request_url == URL and env.http_status == 200:
                identity = env.request_params["station"], env.request_params["year"]
                completed.setdefault(identity, Path(row.locator))
        paths = []
        for year in years:
            if (station, year) in completed:
                paths.append(completed[station, year])
                continue
            paths.append(self._fetch(station, year))
        return paths

    def _fetch(self, station, year):
        """Return the archived 200 response, retrying only failures that may pass."""
        for attempt in range(MAX_ATTEMPTS):
            last_attempt = attempt + 1 == MAX_ATTEMPTS
            requested = self._reserve_request()
            try:
                received, status, body = self._request(station, year)
            except (OSError, HTTPException) as error:
                if last_attempt:
                    raise
                failure = f"{type(error).__name__}: {error}"
            else:
                # Outside the network handler: an archive failure must never be retried.
                path = self._archive(station, year, requested, received, status, body)
                if status == 200:
                    return path
                failure = f"{path}: HTTP {status}"
                if last_attempt or not (status in (408, 429) or 500 <= status < 600):
                    raise ValueError(failure)
            LOGGER.warning(
                "Request failed station=%s year=%s attempt=%d: %s",
                station,
                year,
                attempt + 1,
                failure,
            )
            self.sleep(RETRY_BACKOFF * 2**attempt)
        raise AssertionError("Unreachable retry state")

    def _reserve_request(self):
        clock = self.raw_root / ".last_request.json"
        if clock.exists():
            last = datetime.fromisoformat(json.loads(clock.read_text())["requested_at"])
            self.sleep(max(0, 1 - (self.now() - last).total_seconds()))
        if self.budget:
            self.budget.check(8_000_000)
        requested = self.now()
        atomic_json(clock, {"requested_at": requested.isoformat()})
        return requested

    def _request(self, station, year):
        request = Request(
            URL + "?" + urlencode({"station": station, "year": year}),
            headers={"User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"},
        )
        try:
            response = self.open_url(request, timeout=60)
        except HTTPError as error:
            response = error
        with response:
            body, status = response.read(), response.status
        return self.now(), status, body

    def _archive(self, station, year, requested, received, status, body):
        envelope = {
            "request_url": URL,
            "request_params": {"station": station, "year": year},
            "http_status": status,
            "requested_at": requested.isoformat(),
            "received_at": received.isoformat(),
            **body_fields(body),
        }
        directory = self.raw_root / received.date().isoformat()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
        payload = gzip.compress(json.dumps(envelope).encode())
        if self.budget:
            self.budget.check(2 * len(payload))
        temporary = path.with_suffix(".partial")
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        temporary.unlink()
        return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--station", default="KNYC")
    parser.add_argument("--start-year", type=int, default=2020)
    parser.add_argument("--end-year", type=int, default=2026)
    args = parser.parse_args()
    for path in ClimateCollector(args.raw_root).collect(
        args.station, range(args.start_year, args.end_year + 1)
    ):
        print(path)


if __name__ == "__main__":
    main()
