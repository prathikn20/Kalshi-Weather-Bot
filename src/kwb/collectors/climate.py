"""Archive IEM annual CLI responses without interpreting their bodies.

Provider: https://mesonet.agron.iastate.edu/json/cli.py?help
No numeric public quota is documented; requests are conservatively spaced 1 s.
"""

import argparse
import fcntl
import gzip
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from kwb.collectors.raw import body_fields
from kwb.ops.download_budget import TaskDiskBudget
from kwb.store import atomic_json, read_envelopes

URL = "https://mesonet.agron.iastate.edu/json/cli.py"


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
            clock = self.raw_root / ".last_request.json"
            if clock.exists():
                last = datetime.fromisoformat(json.loads(clock.read_text())["requested_at"])
                self.sleep(max(0, 1 - (self.now() - last).total_seconds()))
            if self.budget:
                self.budget.check(8_000_000)
            params = {"station": station, "year": year}
            requested = self.now()
            atomic_json(clock, {"requested_at": requested.isoformat()})
            request = Request(
                URL + "?" + urlencode(params),
                headers={
                    "User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"
                },
            )
            try:
                response = self.open_url(request, timeout=60)
            except HTTPError as error:
                response = error
            with response:
                body, status = response.read(), response.status
            received = self.now()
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
            paths.append(path)
            if status != 200:
                raise ValueError(f"{path}: HTTP {status}")
        return paths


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
