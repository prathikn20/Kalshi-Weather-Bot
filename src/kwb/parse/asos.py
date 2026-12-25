"""Parse archived IEM METAR tables into observations with an explicit delay.

Only the remarks T group gives tenths of a degree Celsius (for example T02280056
is 22.8 C). The body's whole-degree value can be 0.9 F off, so a report without
a T group keeps a null temperature.
Reference: Federal Meteorological Handbook No. 1, section 12.7.2.
"""

import argparse
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kwb.collectors.asos import HEADER, URL, request_params
from kwb.schemas import Observation
from kwb.stations import configured
from kwb.store import Store, StoreError, atomic_json, raw_hours, read_envelopes

AVAILABILITY_DELAY = timedelta(minutes=30)
T_GROUP = re.compile(r" T([01])(\d{3})(?:[01]\d{3})?(?=[ =]|$)")


def temperature_tenths_c(metar: str) -> int | None:
    groups = T_GROUP.findall(" " + metar.partition(" RMK ")[2])
    if len(groups) != 1:
        return None  # Absent, or ambiguous because two messages were merged.
    sign, digits = groups[0]
    return -int(digits) if sign == "1" else int(digits)


def is_original(metar: str) -> bool:
    """False for corrections, merged messages and text the archive filled in later."""
    tokens = metar.split()
    return (
        "COR" not in tokens and "IEM_GHCNH" not in tokens and len(T_GROUP.findall(" " + metar)) <= 1
    )


def parse_row(line: str, station: str, provenance: dict) -> Observation:
    fields = line.split(",", 3)
    short = station.removeprefix("K")
    if len(fields) != 4 or fields[0] != short:
        raise ValueError(f"Unexpected observation row {line!r}")
    valid = datetime.strptime(fields[1], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
    metar = fields[3].strip()
    tokens = metar.split()
    names = {station, short} if "IEM_GHCNH" in tokens else {station}
    if not names & set(tokens[:3]) or valid.strftime("%d%H%MZ") not in tokens[:4]:
        raise ValueError(f"METAR identity disagrees with its row: {line!r}")
    return Observation(
        station=station,
        valid_at=valid,
        available_at=valid + AVAILABILITY_DELAY,
        availability_basis="metar_valid_plus_30m",
        is_original=is_original(metar),
        temperature_tenths_c=temperature_tenths_c(metar),
        metar=metar,
        **provenance,
    )


def parse(paths, store: Store) -> dict:
    stations = {name.removeprefix("K"): name for name in configured()}
    report = {"envelopes": 0, "skipped_responses": [], "stations": {}}
    for files in raw_hours(paths).values():
        envelopes, _ = read_envelopes(files, source="iem_asos")
        for raw in envelopes:
            report["envelopes"] += 1
            env = raw.envelope
            try:
                if env.request_url != URL:
                    raise ValueError("Unexpected IEM endpoint")
                if env.http_status != 200 or not env.body.startswith(HEADER):
                    report["skipped_responses"].append(raw.source_id)
                    continue
                params = env.request_params
                station = stations[params["station"]]
                start = date(params["year1"], params["month1"], params["day1"])
                end = date(params["year2"], params["month2"], params["day2"])
                if params != request_params(station, start, end):
                    raise ValueError("Unexpected observation request parameters")
                lines = env.body.splitlines()
                if lines[0] != HEADER:
                    raise ValueError("Unexpected observation columns")
                provenance = dict(
                    requested_at=env.requested_at,
                    received_at=env.received_at,
                    source_id=raw.source_id,
                    source_sha256=raw.sha256,
                )
                rows, rejected = [], []
                for line in lines[1:]:
                    if line.endswith(",M"):
                        rejected.append(line)  # The archive holds no report text.
                        continue
                    rows.append(parse_row(line, station, provenance))
                if any(not start <= r.valid_at.date() < end for r in rows):
                    raise ValueError("Observation outside the requested dates")
                store.publish_observations(rows)
            except (ValueError, KeyError, TypeError) as error:
                raise StoreError(f"{raw.locator}: {error}") from error
            total = report["stations"].setdefault(
                station, {"reports": 0, "not_original": 0, "no_t_group": 0, "no_text": []}
            )
            total["reports"] += len(rows)
            total["not_original"] += sum(not r.is_original for r in rows)
            total["no_t_group"] += sum(r.temperature_tenths_c is None for r in rows)
            total["no_text"] += rejected
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    report = parse(args.inputs, Store(args.store))
    atomic_json(args.report, report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
