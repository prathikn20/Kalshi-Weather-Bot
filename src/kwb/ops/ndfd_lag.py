"""Measure filename-to-first-sighting lag from archived NDFD listing polls."""

import argparse
import base64
import math
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from kwb.collectors.ndfd import parse_listing
from kwb.parse.ndfd import ObjectInfo
from kwb.store import atomic_json, raw_hours, read_envelopes

CYCLE = timedelta(minutes=5)


def cycle_at(value: datetime) -> datetime:
    return value.replace(minute=value.minute // 5 * 5, second=0, microsecond=0)


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        raise ValueError("No uncensored delays")
    return sorted(values)[math.ceil(fraction * len(values)) - 1]


def measure(pages) -> dict:
    """A complete adjacent poll brackets arrival, regardless of filename age."""
    cycles = defaultdict(list)
    sightings = defaultdict(list)
    evidence = []
    for raw in pages:
        env = raw.envelope
        params = env.request_params
        url = urlsplit(env.request_url)
        if (url.scheme, url.netloc, url.path) != ("https", "noaa-ndfd-pds.s3.amazonaws.com", "/"):
            raise ValueError(f"Unexpected NDFD origin: {raw.locator}")
        query = parse_qs(url.query)
        if query != {k: [str(v)] for k, v in params.items()}:
            raise ValueError(f"Request URL/parameters disagree: {raw.locator}")
        slot = cycle_at(env.requested_at)
        listing = None
        error = None
        if env.http_status == 200:
            try:
                if params.get("list-type") != "2" or not isinstance(params.get("prefix"), str):
                    raise ValueError("Invalid listing parameters")
                body = base64.b64decode(env.body) if env.body_encoding else env.body.encode()
                listing = parse_listing(body, params["prefix"], env.received_at)
            except (ValueError, ET.ParseError) as exc:
                error = str(exc)
        cycles[slot].append((env, listing, error))
        evidence.append({"source_id": raw.source_id, "sha256": raw.sha256})
        if listing:
            for key, received in listing.arrivals:
                if key.rsplit("/", 1)[-1].startswith("YGUZ98_KWBN_"):
                    _ = ObjectInfo(key, 1, "arrival").filename_time
                    sightings[key].append((received, slot))
    successful = {}
    for slot, entries in cycles.items():
        expected = {
            f"wmo/maxt/{(slot - offset):%Y/%m/%d}/" for offset in (timedelta(), timedelta(days=1))
        }
        complete = {}
        invalid = any(
            error or env.received_at > slot + timedelta(minutes=4) for env, _, error in entries
        )
        for prefix in expected:
            chain = defaultdict(list)
            for env, listing, _ in entries:
                if listing and env.request_params["prefix"] == prefix:
                    chain[env.request_params.get("continuation-token")].append(listing)
            token, visited, keys = None, set(), set()
            while token not in visited and len(chain[token]) == 1:
                visited.add(token)
                page = chain[token][0]
                page_keys = {key for key, _ in page.arrivals}
                if keys & page_keys:
                    break
                keys.update(page_keys)
                token = page.next_token
                if token is None:
                    if len(visited) == len(chain):
                        complete[prefix] = keys
                    break
        if not invalid and set(complete) == expected:
            successful[slot] = complete
    rows = []
    for key, observations in sorted(sightings.items()):
        first_seen = min(t for t, _ in observations)
        slots = {slot for t, slot in observations if t == first_seen}
        slot = next(iter(slots))
        previous = slot - CYCLE
        prefix = key.rsplit("/", 1)[0] + "/"
        reason = None
        if len(slots) != 1 or first_seen >= slot + CYCLE:
            reason = "ambiguous_cycle"
        elif previous not in successful:
            reason = "startup" if previous < min(cycles) else "outage_or_incomplete_previous_poll"
        elif prefix not in successful[previous]:
            reason = "previous_prefix_not_completely_listed"
        elif key in successful[previous][prefix]:
            reason = "previous_poll_already_contained_key"
        filename = ObjectInfo(key, 1, "arrival").filename_time
        delay = (first_seen - filename).total_seconds()
        if delay < 0:
            raise ValueError(f"Negative arrival delay: {key}")
        rows.append(
            {
                "key": key,
                "filename_time": filename.isoformat(),
                "first_seen_at": first_seen.isoformat(),
                "delay_seconds": delay,
                "censored_reason": reason,
            }
        )
    delays = [r["delay_seconds"] for r in rows if r["censored_reason"] is None]
    statistics = (
        {f"p{int(q * 100)}_seconds": percentile(delays, q) for q in (0.5, 0.9, 0.99)}
        if delays
        else {}
    )
    lag = math.ceil(statistics["p99_seconds"] / 300) * 300 if delays else None
    share = len(delays) / len(rows) if rows else 0
    return {
        "version": 1,
        "method": "nearest-rank; ceil to 300 seconds; adjacent complete poll censoring",
        "n": len(delays),
        "keys_seen": len(rows),
        "censored_count": len(rows) - len(delays),
        "censored_per_reason": dict(
            Counter(r["censored_reason"] for r in rows if r["censored_reason"])
        ),
        "uncensored_share": share,
        **statistics,
        "max_seconds": max(delays) if delays else None,
        "lag_seconds": lag,
        "count_above_l": sum(d > lag for d in delays) if delays else None,
        "date_range": [
            min((r["first_seen_at"] for r in rows), default=None),
            max((r["first_seen_at"] for r in rows), default=None),
        ],
        "gate_passed": bool(delays) and share >= 0.5,
        "successful_polls": len(successful),
        "observed_cycles": len(cycles),
        "rows": rows,
        "input_envelopes": evidence,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()

    def pages():
        for paths in raw_hours([args.raw_root]).values():
            yield from read_envelopes(paths, source="ndfd")[0]

    report = measure(pages())
    atomic_json(args.report, report)
    print({k: v for k, v in report.items() if k not in ("rows", "input_envelopes")})
    return 0 if report["gate_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
