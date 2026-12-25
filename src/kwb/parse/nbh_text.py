"""Parse archived NBM hourly text (NBH) cards.

Layout: https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.1
Cells are three characters wide from column 5. The UTC row names each valid hour,
and it must agree with the cycle before any temperature is used.
"""

import argparse
import base64
import gzip
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from kwb.parse.nbm_text import MissingInput, cell
from kwb.schemas import NBHForecast, nbh_key
from kwb.store import Store, StoreError, atomic_json

HEADER = re.compile(
    rb"^ ([A-Z0-9]+) +NBM(?: +V[0-9]+\.[0-9]+)? +NBH GUIDANCE +"
    rb"([0-9]{1,2}/[0-9]{1,2}/[0-9]{4}) +([0-9]{4}) UTC[^\r\n]*\r?\n",
    re.M,
)
HOURS = 25


def card_offsets(body: bytes) -> dict[str, int]:
    return {m[1].decode(): m.start() for m in HEADER.finditer(body)}


def isolate_card(body: bytes, station: str) -> bytes | None:
    """Return a card only when the next header proves it is complete."""
    headers = list(HEADER.finditer(body))
    for header, following in zip(headers[:-1], headers[1:], strict=True):
        if header[1] == station.encode():
            return body[header.start() : following.start()]
    return None


def available_at(response: dict) -> datetime:
    return parsedate_to_datetime(response["headers"]["last-modified"]) + timedelta(minutes=5)


def parse_card(response: dict, station: str, source_id: str) -> NBHForecast:
    body = base64.b64decode(response["body_base64"], validate=True)
    start, end = response["range"]
    size = response["headers"]["content-range"].partition("/")[2]
    if (
        response["status"] != 206
        or len(body) != end - start + 1
        or response["headers"]["content-range"] != f"bytes {start}-{end}/{size}"
    ):
        raise ValueError("NBH range response is incomplete")
    card = isolate_card(body, station)
    if card is None:
        raise ValueError(f"No complete {station} card in range")
    header = HEADER.match(card)
    printed = (header[2] + b" " + header[3]).decode()
    cycle = datetime.strptime(printed, "%m/%d/%Y %H%M").replace(tzinfo=UTC)
    if nbh_key(cycle) != response["key"]:
        raise ValueError("Card header disagrees with its object key")
    rows = {}
    for line in card.splitlines()[1:]:
        name = line[1:4].decode("ascii").strip()
        if not name:
            continue
        if name in rows:
            raise ValueError(f"Duplicate card row {name}")
        rows[name] = line
    for name in ("UTC", "TMP", "TSD"):
        if name not in rows:
            raise MissingInput(f"missing required row {name}")
    columns = [5 + 3 * index for index in range(HOURS)]
    for lead, column in enumerate(columns, start=1):
        if cell(rows["UTC"], column) != (cycle + timedelta(hours=lead)).hour:
            raise ValueError("UTC row disagrees with the cycle")
    return NBHForecast(
        station=station,
        key=response["key"],
        cycle_at=cycle,
        etag=response["headers"]["etag"],
        last_modified=parsedate_to_datetime(response["headers"]["last-modified"]),
        available_at=available_at(response),
        availability_basis="s3_last_modified_plus_5m",
        temperature_f=tuple(cell(rows["TMP"], c) for c in columns),
        spread_f=tuple(cell(rows["TSD"], c) for c in columns),
        requested_at=datetime.fromisoformat(response["requested_at"]),
        received_at=datetime.fromisoformat(response["received_at"]),
        source_id=source_id,
        card_sha256=hashlib.sha256(card).hexdigest(),
    )


def parse(paths, store: Store) -> dict:
    """Publish one shard per target month and ledger every unusable card."""
    report = {"cards": Counter(), "unusable": []}
    months = defaultdict(list)
    for path in sorted(paths):
        months[path.name[:7]].append(path)
    for month, files in months.items():
        rows = {}
        for path in files:
            for line in gzip.decompress(path.read_bytes()).splitlines():
                record = json.loads(line)
                station = record["station"]
                source = f"nbm_nbh/{path.name}"
                if "missing" in record:
                    report["unusable"].append([source, station, record["key"], record["missing"]])
                    continue
                try:
                    row = parse_card(record["response"], station, source)
                except MissingInput as error:
                    key = record["response"]["key"]
                    report["unusable"].append([source, station, key, str(error)])
                    continue
                except (ValueError, KeyError) as error:
                    raise StoreError(f"{path} {station}: {error}") from error
                rows[station, row.cycle_at] = row
                report["cards"][station] += 1
        if not rows:
            raise StoreError(f"No usable NBH card in {month}")
        store.publish_nbh(list(rows.values()))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_root", type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    report = parse(args.raw_root.glob("*.jsonl.gz"), Store(args.store))
    atomic_json(args.report, report)
    print(json.dumps({"cards": report["cards"], "unusable": len(report["unusable"])}))


if __name__ == "__main__":
    main()
