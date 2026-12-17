"""Parse archived IEM CLI history, preserving issuance and receipt provenance."""

import argparse
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kwb.schemas import ClimateHigh, ClimateResponseInput
from kwb.stations import climate_bounds
from kwb.store import Store, StoreError, atomic_json, raw_hours, read_envelopes, strict_json


def parse(paths, store, *, station="KNYC", report=None):
    report = report if report is not None else {"envelopes": 0, "rows": 0, "errors": []}
    try:
        for files in raw_hours(paths).values():
            envelopes, _ = read_envelopes(files, source="iem_cli")
            for raw in envelopes:
                report["envelopes"] += 1
                try:
                    env = raw.envelope
                    if env.http_status != 200:
                        raise ValueError(f"HTTP {env.http_status}")
                    if env.request_url != "https://mesonet.agron.iastate.edu/json/cli.py":
                        raise ValueError("Unexpected IEM endpoint")
                    if (
                        set(env.request_params) != {"station", "year"}
                        or env.request_params["station"] != station
                    ):
                        raise ValueError("Wrong requested station or parameters")
                    year = env.request_params["year"]
                    if type(year) is not int:
                        raise ValueError("Invalid climate year")
                    response = ClimateResponseInput.model_validate(strict_json(env.body))
                    rows, seen = [], set()
                    for item in response.results:
                        day = date.fromisoformat(item.valid)
                        if item.station != station or day.year != year:
                            raise ValueError("Wrong station or year")
                        if day in seen:
                            raise ValueError("Duplicate climate day")
                        seen.add(day)
                        issue = datetime.strptime(item.product[:12], "%Y%m%d%H%M").replace(
                            tzinfo=UTC
                        )
                        _start, end = climate_bounds(station, day)
                        rows.append(
                            ClimateHigh(
                                station=station,
                                target_date=day,
                                product_id=item.product,
                                issued_at=issue,
                                received_at=env.received_at,
                                available_at=issue + timedelta(hours=24),
                                availability_basis="product_issue_plus_24h",
                                high_f=None if item.high == "M" else item.high,
                                is_final=issue >= end,
                                source_id=raw.source_id,
                                source_sha256=raw.sha256,
                                requested_at=env.requested_at,
                            )
                        )
                    store.publish_climate_highs(rows)
                    report["rows"] += len(rows)
                except (ValueError, KeyError, TypeError) as error:
                    raise StoreError(f"{raw.locator}: {error}") from error
    except (ValueError, OSError) as error:
        report["errors"].append(str(error))
        raise
    return report


def coverage(store, start, end, as_of, *, station="KNYC"):
    rows = {
        r.target_date: r
        for r in store.get_climate_highs(station, as_of)
        if start <= r.target_date <= end
    }
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    delayed = []
    for r in rows.values():
        _start, day_end = climate_bounds(station, r.target_date)
        if r.issued_at > day_end + timedelta(hours=24):
            delayed.append({"day": str(r.target_date), "product": r.product_id})
    return {
        "requested_days": len(days),
        "stored_days": len(rows),
        "numeric_days": sum(r.high_f is not None for r in rows.values()),
        "label_days": sum(r.label is not None for r in rows.values()),
        "missing_days": [str(d) for d in days if d not in rows],
        "missing_highs": [str(d) for d, r in rows.items() if r.high_f is None],
        "nonfinal": [
            {"day": str(d), "product": r.product_id} for d, r in rows.items() if not r.is_final
        ],
        "issued_over_24h_after_day_end": delayed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--station", default="KNYC")
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    report = {"envelopes": 0, "rows": 0, "errors": []}
    try:
        parse(args.inputs, Store(args.store), station=args.station, report=report)
        report["coverage"] = coverage(
            Store(args.store),
            date(2020, 4, 16),
            date(2026, 12, 14),
            datetime.max.replace(tzinfo=UTC),
            station=args.station,
        )
        report["visible_at_run_time"] = coverage(
            Store(args.store),
            date(2020, 4, 16),
            date(2026, 12, 14),
            datetime.now(UTC),
            station=args.station,
        )
    finally:
        atomic_json(args.report, report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
