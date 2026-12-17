"""Multi-station input accounting and bounded acquisition; never scores forecasts."""

import argparse
import base64
import hashlib
import json
import sqlite3
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from kwb.collectors.nbm_text import NBMTextCollector
from kwb.forecast.baselines import NoPrediction, decision_time, latest_forecast
from kwb.ops.nbm_text_backfill import choose_day, pilot_dates, target_dates
from kwb.parse.nbm_text import HEADER, CardNotIsolated, MissingInput, isolate_card, parse_card
from kwb.schemas import NBMTextObject, NBMTextRaw
from kwb.stations import configured
from kwb.store import Store, atomic_json, file_checksums

CITIES = tuple(s for s in configured() if s != "KNYC")
PRODUCTS = ("NBP", "NBS", "NDFD", "CLI")


def coverage_summary(rows, days, stations=CITIES):
    expected = {(s, p, str(d)) for s in stations for p in PRODUCTS for d in days}
    keys = [(r["station"], r["product"], r["day"]) for r in rows]
    if len(keys) != len(set(keys)) or set(keys) != expected:
        raise ValueError("Every station/product/date must have exactly one accounting row")
    summaries = {}
    for station in stations:
        current = [r for r in rows if r["station"] == station]
        missing = {
            p: {r["day"] for r in current if r["product"] == p and not r["usable"]}
            for p in PRODUCTS
        }
        union = set().union(*missing.values())
        summaries[station] = dict(
            missing_by_product={p: len(v) for p, v in missing.items()},
            missing_union=len(union),
            unusable=len(union) >= 103,
            forecast_missing_union=len(set().union(*(missing[p] for p in PRODUCTS[:3]))),
            excluded_by_reason=dict(Counter(r["reason"] for r in current if not r["usable"])),
        )
    return summaries


def seed_offset(station, obj, positions, pairs, completed):
    nyc = positions.get(("KNYC", obj.key, obj.etag))
    known = [p for p in pairs if p["station"] == station and p["product"] == obj.product]
    if nyc is not None and known:
        closest = min(known, key=lambda p: abs((p["cycle_at"] - obj.cycle_at).total_seconds()))
        return nyc + closest["distance"], "same-object NYC plus nearest paired station distance"
    old = [h for h in completed if h[0] == station and h[1] == obj.product]
    if old:
        closest = min(old, key=lambda h: abs((h[2] - obj.cycle_at).total_seconds()))
        return closest[3], "nearest completed station/product date"
    return None, "no completed seed; bounded search"


def raw_record(saved):
    key = saved["url"].split(".com/", 1)[1]
    cycle = datetime.strptime(key[6:14] + key[15:17], "%Y%m%d%H").replace(tzinfo=UTC)
    size = int(saved["headers"]["content-range"].split("/")[1])
    return NBMTextRaw(
        object=NBMTextObject(
            bucket="noaa-nbm-grib2-pds",
            key=key,
            product="NBP" if "nbptx" in key else "NBS",
            cycle_at=cycle,
            etag=saved["etag"],
            object_size=size,
            last_modified=parsedate_to_datetime(saved["headers"]["last-modified"]),
        ),
        requested_at=saved["requested_at"],
        received_at=saved["received_at"],
        http_status=saved["status"],
        headers=saved["headers"],
        range_start=saved["range"][0],
        range_end=saved["range"][1],
        body_base64=saved["body_base64"],
        source_sha256=saved["source_sha256"],
    )


def remember(collector, station, raw):
    _body, offset, _end = isolate_card(
        base64.b64decode(raw.body_base64),
        station=station,
        at_object_end=raw.range_end + 1 == raw.object.object_size,
    )
    identity = hashlib.sha256((raw.object.key + raw.object.etag).encode()).hexdigest()
    if station != "KNYC":
        identity = station + "-" + identity
    path = collector.state_root / "cards" / (identity + ".json")
    if not path.exists():
        atomic_json(path, raw.model_dump(mode="json"))
    hint = (station, raw.object.product, raw.object.cycle_at, raw.range_start + offset)
    if hint not in collector.station_hints:
        collector.station_hints.append(hint)
    return hint[3]


def prime_archives(root, collector, store):
    positions, pairs = {}, []
    for station, raw in Store(collector.state_root).iter_nbm_card_raw():
        _card, start, _end = isolate_card(
            base64.b64decode(raw.body_base64),
            station=station,
            at_object_end=raw.range_end + 1 == raw.object.object_size,
        )
        positions[station, raw.object.key, raw.object.etag] = raw.range_start + start
    survey = list(
        Store(root / "state/phase3-input-survey").iter_nbm_survey_raw(set(CITIES) | {"KNYC"})
    )
    collector.db.execute(
        "CREATE TABLE IF NOT EXISTS external_object_reads "
        "(source TEXT PRIMARY KEY, object_key TEXT, bytes INTEGER)"
    )
    for station, raw in survey:
        positions[station, raw.object.key, raw.object.etag] = raw.range_start
        collector.db.execute(
            "INSERT OR IGNORE INTO external_object_reads VALUES(?,?,?)",
            (raw.archive_source, raw.object.key, raw.object.object_size),
        )
    for (station, key, etag), offset in positions.items():
        if station == "KNYC" or ("KNYC", key, etag) not in positions:
            continue
        cycle = datetime.strptime(key[6:14] + key[15:17], "%Y%m%d%H").replace(tzinfo=UTC)
        pairs.append(
            dict(
                station=station,
                product="NBP" if "nbptx" in key else "NBS",
                cycle_at=cycle,
                distance=offset - positions["KNYC", key, etag],
            )
        )
    existing = set()
    for station in CITIES:
        for accessor in (store.get_nbp_forecasts, store.get_nbs_forecasts):
            for row in accessor(station, datetime.max.replace(tzinfo=UTC)):
                existing.add((station, row.key, row.etag))
    recovered = 0

    def accept(station, raw):
        nonlocal recovered
        identity = (station, raw.object.key, raw.object.etag)
        if identity in existing:
            return
        try:
            offset = remember(collector, station, raw)
            day = raw.object.cycle_at.date() + timedelta(days=1)
            positions[station, raw.object.key, raw.object.etag] = offset
            if not date(2020, 9, 30) <= day <= date(2026, 12, 14):
                return
            row = parse_card(raw, day, station=station)
        except (CardNotIsolated, MissingInput):
            return
        store.publish_nbm_text([row])
        existing.add(identity)
        recovered += 1

    # Prefer actual retained network receipt metadata wherever a completed range exists.
    for _path, saved in Store(root / "raw/nbm_text").iter_nbm_raw():
        if not saved["range"] or saved["status"] != 206:
            continue
        body = base64.b64decode(saved["body_base64"])
        names = {h[1].decode("ascii") for h in HEADER.finditer(body)} & set(CITIES)
        if names:
            raw = raw_record(saved)
            for station in sorted(names):
                accept(station, raw)
    for station, raw in survey:
        if station != "KNYC":
            accept(station, raw)
    atomic_json(
        root / "state/phase3-cities/nbm-seeds.json",
        {
            "paired_distances": [{**p, "cycle_at": p["cycle_at"].isoformat()} for p in pairs],
            "recovered_new_station_rows": recovered,
        },
    )
    return positions, pairs


def run_nbm(root, *, pilot, refined=False, report_name=None):
    state = root / "state/phase3-cities"
    collector = NBMTextCollector(root / "raw/nbm_text", root / "state/phase3-baseline2/acquisition")
    store = Store(root / "data/nbm_text")
    positions, pairs = prime_archives(root, collector, store)
    checkpoint = sqlite3.connect(state / "nbm-completion.sqlite")
    checkpoint.execute(
        "CREATE TABLE IF NOT EXISTS completed "
        "(station TEXT,product TEXT,day TEXT,payload TEXT,PRIMARY KEY(station,product,day))"
    )
    pilot_days = (
        [
            d + timedelta(days=1) if d < date(2026, 12, 14) else d - timedelta(days=1)
            for d in pilot_dates()
        ]
        if refined
        else pilot_dates()
    )
    jobs = [
        (d, p, s)
        for d in (pilot_days if pilot else target_dates())
        for p in ("NBP", "NBS")
        for s in CITIES
    ]
    before = collector.counts()
    started = time.monotonic()
    fresh = 0
    accounted = []
    for index, (day, product, station) in enumerate(jobs):
        old = checkpoint.execute(
            "SELECT payload FROM completed WHERE station=? AND product=? AND day=?",
            (station, product, str(day)),
        ).fetchone()
        if old:
            accounted.append(json.loads(old[0]))
            continue
        # Choose a hint separately for each attempted cycle by wrapping only this request.
        original_fetch = collector.fetch_card

        def fetch(obj, *, hint_offset=None, station=station, original_fetch=original_fetch):
            hint, reason = seed_offset(station, obj, positions, pairs, collector.station_hints)
            nyc = positions.get(("KNYC", obj.key, obj.etag))
            others = sorted(
                (p for p in pairs if p["station"] == station and p["product"] == obj.product),
                key=lambda p: abs((p["cycle_at"] - obj.cycle_at).total_seconds()),
            )
            secondary = (
                list(dict.fromkeys(nyc + p["distance"] for p in others))[:12]
                if nyc is not None
                else []
            )
            raw = original_fetch(
                obj, hint_offset=hint, station=station, secondary_offsets=secondary
            )
            offset = remember(collector, station, raw)
            positions[station, obj.key, obj.etag] = offset
            nyc = positions.get(("KNYC", obj.key, obj.etag))
            if nyc is not None:
                pairs.append(
                    dict(
                        station=station,
                        product=obj.product,
                        cycle_at=obj.cycle_at,
                        distance=offset - nyc,
                    )
                )
            return raw

        collector.fetch_card = fetch
        try:
            row = {
                **choose_day(collector, store, product, day, station=station),
                "station": station,
            }
        finally:
            collector.fetch_card = original_fetch
        with checkpoint:
            checkpoint.execute(
                "INSERT INTO completed VALUES(?,?,?,?)",
                (station, product, str(day), json.dumps(row)),
            )
        accounted.append(row)
        fresh += 1
        if fresh % 50 == 0:
            print(
                json.dumps(
                    {
                        "completed": index + 1,
                        "total": len(jobs),
                        "day": str(day),
                        "requests": collector.counts()["requests"] - before["requests"],
                    }
                ),
                flush=True,
            )
    after = collector.counts()
    summary = dict(
        rows=accounted,
        request_delta=after["requests"] - before["requests"],
        byte_delta=after["bytes"] - before["bytes"],
        fresh_cards=fresh,
        usable=sum(r["usable"] for r in accounted),
        elapsed_seconds=time.monotonic() - started,
    )
    if pilot:
        usable_fresh = sum(r["usable"] for r in accounted)
        summary["requests_per_card"] = (
            summary["request_delta"] / usable_fresh if usable_fresh else None
        )
        summary["projected_total_requests"] = (
            summary["requests_per_card"] * 27204 if usable_fresh else None
        )
        summary["projected_body_bytes"] = summary["byte_delta"] / max(1, fresh) * 27204
        summary["projected_seconds"] = summary["elapsed_seconds"] / max(1, fresh) * 27204
    atomic_json(
        state
        / (
            report_name
            or (
                "nbm-pilot-refined.json"
                if refined
                else "nbm-pilot.json"
                if pilot
                else "nbm-backfill.json"
            )
        ),
        summary,
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}), flush=True)


def audit_nbm_replay(root, *, finalize=False):
    """Replay each published identity from its retained first accepted raw card."""
    collector = NBMTextCollector(root / "raw/nbm_text", root / "state/phase3-baseline2/acquisition")
    store = Store(root / "data/nbm_text")
    before = collector.counts()
    if finalize:
        # A range acquired for one station can contain complete neighboring cards.
        # Publish those before freezing the final corpus and proving a stable rerun.
        prime_archives(root, collector, store)
        reconcile_nbm_accounting(root, store)
    manifest = store.root / "nbm-manifest.json"
    before_manifest = manifest.read_bytes()
    rows = []
    for station in CITIES:
        for accessor in (store.get_nbp_forecasts, store.get_nbs_forecasts):
            for row in accessor(station, datetime.max.replace(tzinfo=UTC)):
                identity = station + "/" + row.key + "/" + row.etag
                raw = Store(collector.state_root).get_nbm_card_raw(station, row.key, row.etag)
                rebuilt = parse_card(raw, row.target_date, station=station)
                if rebuilt != row:
                    raise RuntimeError("STOP: retained raw replay changed " + identity)
                rows.append(row.model_dump(mode="json"))
    if manifest.read_bytes() != before_manifest:
        raise RuntimeError("STOP: independent replay changed the published corpus")
    if collector.counts() != before:
        raise RuntimeError("STOP: local replay issued a request")
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    report = dict(rows=len(rows), row_sha256=digest, request_delta=0, finalization=finalize)
    atomic_json(
        root / "state/phase3-cities" / ("nbm-finalize.json" if finalize else "nbm-replay.json"),
        report,
    )
    print(json.dumps(report), flush=True)


def reconcile_nbm_accounting(root, store):
    """Keep the selected-input ledger consistent with completed neighboring ranges."""
    from kwb.forecast.baseline2 import nbm_row

    checkpoint = sqlite3.connect(root / "state/phase3-cities/nbm-completion.sqlite")
    accounting = []
    for station in CITIES:
        for product, accessor in (
            ("NBP", store.get_nbp_forecasts),
            ("NBS", store.get_nbs_forecasts),
        ):
            groups = {}
            for row in accessor(station, datetime.max.replace(tzinfo=UTC)):
                groups.setdefault(row.target_date, []).append(row)
            for day in target_dates():
                saved = checkpoint.execute(
                    "SELECT payload FROM completed WHERE station=? AND product=? AND day=?",
                    (station, product, str(day)),
                ).fetchone()
                if saved is None:
                    raise ValueError("Every acquisition identity must finish before finalization")
                original = json.loads(saved[0])
                try:
                    chosen = nbm_row(
                        groups.get(day, []), day, decision_time(day), product, station=station
                    )
                except NoPrediction:
                    if original["usable"]:
                        raise RuntimeError("STOP: a completed usable input vanished") from None
                    chosen = None
                if chosen is not None and (not original["usable"] or original["key"] != chosen.key):
                    current = dict(
                        original,
                        acquisition_selection=original.get(
                            "acquisition_selection",
                            {k: v for k, v in original.items() if k != "ledger"},
                        ),
                        recovered_from_completed_raw=True,
                        usable=True,
                        key=chosen.key,
                        cycle=chosen.cycle_at.hour,
                        version=chosen.header_version,
                        header_version_missing=chosen.header_version_missing,
                        card_start=chosen.card_start,
                    )
                    with checkpoint:
                        checkpoint.execute(
                            "UPDATE completed SET payload=? "
                            "WHERE station=? AND product=? AND day=?",
                            (json.dumps(current), station, product, str(day)),
                        )
                    original = current
                accounting.append(original)
    atomic_json(root / "state/phase3-cities/nbm-finalize-accounting.json", dict(rows=accounting))


def run_climate(root):
    from kwb.parse.climate import coverage, parse

    raw_store = root / "raw/iem_cli"
    all_paths = sorted(raw_store.glob("*/*.json.gz"))
    from kwb.store import read_envelopes

    raw, _ = read_envelopes(all_paths, source="iem_cli")
    summary = {}
    for station in CITIES:
        paths = [Path(r.locator) for r in raw if r.envelope.request_params["station"] == station]
        report = parse(paths, Store(root / "data/climate"), station=station)
        report["coverage"] = coverage(
            Store(root / "data/climate"),
            date(2020, 1, 1),
            date(2026, 12, 14),
            datetime.now(UTC),
            station=station,
        )
        summary[station] = report
        print(station, report["rows"], "CLI rows published", flush=True)
        atomic_json(root / "state/phase3-cities/cli-publication.json", summary)


def load_ndfd_exceptions(path):
    import csv

    from kwb.parse.ndfd import ObjectInfo

    if not path.exists():
        return {}
    result = {}
    with path.open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ["station", "climate_date", "key", "reason", "evidence"]:
            raise ValueError("Unexpected city NDFD exception columns")
        for row in reader:
            identity = row["station"], row["climate_date"]
            date.fromisoformat(row["climate_date"])
            if row["station"] not in CITIES or identity in result:
                raise ValueError("Unknown station or duplicate station/day exception")
            if row["reason"] != "native-Fahrenheit reconstruction failed" or not row["evidence"]:
                raise ValueError("Only evidenced native-Fahrenheit failures may be excepted")
            _ = ObjectInfo(row["key"], 1, "exception-validation").filename_time
            result[identity] = row
    if any(sum(s == station for s, d in result) > 10 for station in CITIES):
        raise ValueError("More than ten city reconstruction exceptions")
    return result


def run_ndfd(root):
    import csv
    from collections import defaultdict

    from kwb.collectors.ndfd_cache import NDFDCache
    from kwb.ops.ndfd_backfill import point_records, stored_rows
    from kwb.parse.ndfd import NoQualifyingIssuance, ObjectInfo, select_forecast
    from kwb.parse.ndfd_decode import decode_grib
    from kwb.stations import get_station

    state = root / "state/phase3-cities"
    projection = json.loads(
        (root / "state/ndfd-backfill-2026-12-15/full/projection.json").read_bytes()
    )
    objects = {o["key"]: ObjectInfo(**o) for o in projection["objects"]}
    report_path = root / "state/ndfd-lag-2026-12-15/report.json"
    report_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
    store = Store(root / "data/nws_forecasts")
    cache = NDFDCache(root / "data/ndfd")
    stations = {s: get_station(s) for s in CITIES}
    prior = defaultdict(list)
    for station in CITIES:
        for row in store.get_forecasts(station, datetime.now(UTC)):
            prior[station, row.key].append(row)
    failure_path = state / "ndfd-native-failures.json"
    failures = json.loads(failure_path.read_bytes()) if failure_path.exists() else []
    failed = {(r["station"], r["key"]) for r in failures}
    decoded = {}
    days = []
    exception_file = Path("config/ndfd_city_backfill_exceptions.csv")
    columns = ["station", "climate_date", "key", "reason", "evidence"]
    exceptions = load_ndfd_exceptions(exception_file)
    if not exception_file.exists():
        exception_file.write_text(",".join(columns) + "\n")
    started = time.monotonic()
    for index, item in enumerate(projection["days"]):
        day = date.fromisoformat(item["day"])
        as_of = datetime.fromisoformat(item["as_of"])
        for station in CITIES:
            attempted = []
            selected = None
            reason = "no eligible issuance"
            for key in item["candidates"]:
                obj = objects[key]
                attempted.append(key)
                if (station, key) not in decoded:
                    needed = [s for s in CITIES if (s, key) not in decoded]
                    to_decode = []
                    for name in needed:
                        if (name, key) in failed:
                            decoded[name, key] = None
                        elif prior.get((name, key)):
                            decoded[name, key] = point_records(
                                prior[name, key], stations[name], obj
                            )
                        else:
                            to_decode.append(stations[name])
                    if to_decode:
                        path = cache.get_cached_object(obj)
                        object_sha = file_checksums(path)[2]
                        new_failures = []
                        points = list(
                            decode_grib(
                                path,
                                obj,
                                to_decode,
                                lag=timedelta(seconds=900),
                                native_failures=new_failures,
                            )
                        )
                        failures.extend(new_failures)
                        failed.update((r["station"], r["key"]) for r in new_failures)
                        for site in to_decode:
                            if (site.station, key) in failed:
                                decoded[site.station, key] = None
                            else:
                                current = tuple(
                                    p for p in points if p.station.station == site.station
                                )
                                rows = stored_rows(
                                    current, 900, report_path, report_sha, object_sha
                                )
                                store.publish_forecasts(rows)
                                decoded[site.station, key] = current
                        atomic_json(failure_path, failures)
                points = decoded[station, key]
                if points is None:
                    reason = "native-Fahrenheit reconstruction failed"
                    entry = dict(
                        station=station,
                        climate_date=str(day),
                        key=key,
                        reason=reason,
                        evidence="state/phase3-cities/ndfd-native-failures.json",
                    )
                    old = exceptions.get((station, str(day)))
                    if old is not None and old != entry:
                        raise RuntimeError("STOP: conflicting station/day NDFD exception")
                    exceptions[station, str(day)] = entry
                    if sum(s == station for s, d in exceptions) > 10:
                        raise RuntimeError(
                            "STOP: more than ten NDFD reconstruction exceptions for " + station
                        )
                    with exception_file.open("w", newline="") as stream:
                        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
                        writer.writeheader()
                        writer.writerows(exceptions.values())
                    break
                try:
                    selected = select_forecast(
                        points, station, day, as_of, lag=timedelta(seconds=900)
                    )
                except NoQualifyingIssuance:
                    continue
                break
            if selected is not None and (station, str(day)) in exceptions:
                raise RuntimeError("STOP: stale NDFD station/day exception")
            days.append(
                dict(
                    station=station,
                    day=str(day),
                    usable=selected is not None,
                    attempted=attempted,
                    reason=None if selected else reason,
                    key=selected.obj.key if selected else None,
                )
            )
        if index % 25 == 0:
            atomic_json(
                state / "ndfd-coverage.json",
                dict(
                    days=days,
                    exceptions=list(exceptions.values()),
                    elapsed_seconds=time.monotonic() - started,
                ),
            )
            print(
                json.dumps(
                    {
                        "day": str(day),
                        "decoded_station_objects": len(decoded),
                        "exceptions": len(exceptions),
                    }
                ),
                flush=True,
            )
    atomic_json(
        state / "ndfd-coverage.json",
        dict(
            days=days,
            exceptions=list(exceptions.values()),
            elapsed_seconds=time.monotonic() - started,
        ),
    )


def audit_coverage(root):
    from kwb.forecast.baseline2 import nbm_row

    rows = []
    now = datetime.now(UTC)
    days = target_dates(date(2021, 5, 1), date(2026, 12, 14))
    for station in CITIES:
        climate = {
            r.target_date: r for r in Store(root / "data/climate").get_climate_highs(station, now)
        }
        sources = {
            "NBP": Store(root / "data/nbm_text").get_nbp_forecasts(station, now),
            "NBS": Store(root / "data/nbm_text").get_nbs_forecasts(station, now),
            "NDFD": Store(root / "data/nws_forecasts").get_forecasts(station, now),
        }
        grouped = {}
        for product, values in sources.items():
            groups = {}
            for value in values:
                groups.setdefault(value.target_date, []).append(value)
            grouped[product] = groups
        for day in days:
            cutoff = decision_time(day)
            label = climate.get(day)
            rows.append(
                dict(
                    station=station,
                    product="CLI",
                    day=str(day),
                    usable=label is not None and label.label is not None,
                    reason=None
                    if label is not None and label.label is not None
                    else "final CLI label unavailable",
                )
            )
            for product in ("NBP", "NBS", "NDFD"):
                reason = None
                try:
                    values = grouped[product].get(day, [])
                    if product == "NDFD":
                        latest_forecast([v for v in values if v.available_at <= cutoff], cutoff)
                    else:
                        nbm_row(values, day, cutoff, product, station=station)
                except NoPrediction as error:
                    reason = str(error)
                rows.append(
                    dict(
                        station=station,
                        product=product,
                        day=str(day),
                        usable=reason is None,
                        reason=reason,
                    )
                )
    summary = coverage_summary(rows, days)
    atomic_json(
        root / "state/phase3-cities/input-coverage.json",
        dict(rows=rows, summary=summary, audit_cutoff=now.isoformat()),
    )
    print(json.dumps(summary, indent=2))
    if sum(r["unusable"] for r in summary.values()) > 2:
        raise RuntimeError("STOP: more than two input-unusable cities")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "nbm-pilot",
            "nbm-pilot-refined",
            "nbm",
            "nbm-finalize",
            "nbm-replay",
            "climate",
            "ndfd",
            "coverage",
        ),
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--report-name", help="Separate report for a completed-download rerun")
    args = parser.parse_args()
    if args.command in {"nbm-pilot", "nbm-pilot-refined", "nbm"}:
        run_nbm(
            args.root,
            pilot=args.command != "nbm",
            refined=args.command == "nbm-pilot-refined",
            report_name=args.report_name,
        )
    elif args.command in {"nbm-finalize", "nbm-replay"}:
        audit_nbm_replay(args.root, finalize=args.command == "nbm-finalize")
    elif args.command == "climate":
        run_climate(args.root)
    elif args.command == "ndfd":
        run_ndfd(args.root)
    else:
        audit_coverage(args.root)


if __name__ == "__main__":
    main()
