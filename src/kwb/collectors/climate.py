"""Archive IEM annual CLI responses without interpreting their bodies.

Provider: https://mesonet.agron.iastate.edu/json/cli.py?help
No numeric public quota is documented; requests are conservatively spaced 1 s.
"""

import argparse
import gzip
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from kwb.collectors.raw import body_fields

URL = "https://mesonet.agron.iastate.edu/json/cli.py"


class ClimateCollector:
    def __init__(
        self, raw_root, *, open_url=urlopen, now=lambda: datetime.now(UTC), sleep=time.sleep
    ):
        self.raw_root = Path(raw_root)
        self.open_url, self.now, self.sleep = open_url, now, sleep

    def collect(self, station, years):
        paths = []
        for index, year in enumerate(years):
            if index:
                self.sleep(1)
            params = {"station": station, "year": year}
            requested = self.now()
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
            with path.open("xb") as stream:
                stream.write(gzip.compress(json.dumps(envelope).encode()))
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
