"""Configured settlement identities and year-round local standard-time days."""

import csv
import re
from functools import lru_cache
from pathlib import Path

from kwb.parse.ndfd import Station, climate_day

ISSUERS = {
    "KAUS": "KEWX",
    "KMDW": "KLOT",
    "KDEN": "KBOU",
    "KLAX": "KLOX",
    "KMIA": "KMFL",
    "KNYC": "KOKX",
    "KPHL": "KPHI",
}


@lru_cache
def configured():
    with Path("config/nws_stations.csv").open() as stream:
        sites = list(csv.DictReader(stream))
    with Path("config/station_timezones.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    zones = {r["station"]: r["timezone"] for r in rows}
    if len(zones) != len(rows) or set(zones) != set(ISSUERS):
        raise ValueError("Unexpected configured station timezone identities")
    result = {}
    for row in sites:
        name = row["station_id"]
        if name in result or name not in zones:
            raise ValueError("Duplicate or unknown configured station")
        result[name] = dict(
            station=Station(name, float(row["latitude"]), float(row["longitude"]), zones[name]),
            series=row["series_ticker"],
            cli=row["cli_code"],
            issuer=ISSUERS[name],
        )
    if set(result) != set(zones):
        raise ValueError("Station catalogue differs from timezone configuration")
    return result


def get_station(name):
    if name not in configured():
        raise ValueError("Unknown configured station: " + str(name))
    return configured()[name]["station"]


def climate_bounds(name, day):
    return climate_day(get_station(name), day)


def cli_product_pattern(name):
    get_station(name)
    row = configured()[name]
    return (
        r"[0-9]{12}-"
        + re.escape(row["issuer"])
        + r"-CDUS[0-9]{2}-"
        + re.escape(row["cli"])
        + r"(?:-(?:AA|CC|RR)[A-X])?"
    )
