"""Bounded NBM station-card backfill; no labels or forecast-error scoring."""

import argparse
import json
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from kwb.collectors.nbm_text import NBMTextCollector, ObjectChanged
from kwb.parse.nbm_text import CardNotIsolated, MissingInput, parse_card
from kwb.store import Store, atomic_json

START, END = date(2020, 9, 30), date(2026, 12, 14)
CYCLES = {"NBP": (13, 7), "NBS": (17, 16, 15, 14, 13, 12)}


def target_dates(start=START, end=END):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def choose_day(collector, store, product, day, hint=None, *, station="KNYC"):
    cutoff = datetime.combine(day - timedelta(days=1), datetime.min.time(), UTC) + timedelta(
        hours=18
    )
    ledger = []
    for hour in CYCLES[product]:
        cycle = cutoff.replace(hour=hour)
        obj = collector.object_info(product, cycle)
        if obj is None:
            ledger.append(dict(cycle=cycle.isoformat(), reason="object absent"))
            continue
        if obj.last_modified + timedelta(minutes=5) > cutoff:
            ledger.append(dict(cycle=cycle.isoformat(), reason="upload unavailable at decision"))
            continue
        try:
            if station == "KNYC":
                raw = collector.fetch_card(obj, hint_offset=hint)
                row = parse_card(raw, day)
            else:
                raw = collector.fetch_card(obj, hint_offset=hint, station=station)
                row = parse_card(raw, day, station=station)
        except (CardNotIsolated, MissingInput) as error:
            ledger.append(
                dict(
                    cycle=cycle.isoformat(),
                    key=obj.key,
                    reason=str(error),
                    isolation_failure=isinstance(error, CardNotIsolated),
                )
            )
            continue
        except ObjectChanged:
            # Do not use cached stale listings to guess new availability.
            raise RuntimeError(
                "Object changed: metadata must be refreshed before resuming"
            ) from None
        store.publish_nbm_text([row])
        return dict(
            day=str(day),
            product=product,
            usable=True,
            cycle=hour,
            version=row.header_version,
            header_version_missing=row.header_version_missing,
            key=row.key,
            card_start=row.card_start,
            ledger=ledger,
        )
    return dict(day=str(day), product=product, usable=False, ledger=ledger)


def summarize(rows):
    coverage = Counter(
        (r["day"][:4], r["product"], r.get("version") or ("null" if r["usable"] else "unusable"))
        for r in rows
    )
    missing = {
        p: {
            r["day"]
            for r in rows
            if r["product"] == p and not r["usable"] and r["day"] >= "2021-05-01"
        }
        for p in CYCLES
    }
    isolation = {e["key"] for r in rows for e in r["ledger"] if e.get("isolation_failure")}
    return dict(
        coverage={"/".join(k): v for k, v in sorted(coverage.items())},
        cycles=dict(Counter(f"{r['product']}/{r['cycle']}" for r in rows if r["usable"])),
        ledger_reasons=dict(Counter(e["reason"] for r in rows for e in r["ledger"])),
        missing_by_product={k: len(v) for k, v in missing.items()},
        missing_union=len(set.union(*missing.values())),
        isolation_files=len(isolation),
        null_version_cards={
            p: {
                "count": len(
                    dates := sorted(
                        r["day"]
                        for r in rows
                        if r["product"] == p and r["usable"] and r.get("version") is None
                    )
                ),
                "first_target_date": dates[0] if dates else None,
                "last_target_date": dates[-1] if dates else None,
            }
            for p in CYCLES
        },
    )


def enforce_stops(summary):
    if summary["missing_union"] >= 42:
        raise RuntimeError("STOP: at least 42 target dates lack a usable NBP or NBS input")
    if summary["isolation_files"] > 10:
        raise RuntimeError("STOP: more than ten files could not isolate one complete KNYC card")


def pilot_dates():
    # Twenty dates x two products, covering every archive year and version regimes.
    return [
        date.fromisoformat(d)
        for d in (
            "2020-09-30",
            "2020-12-16",
            "2021-02-16",
            "2021-07-16",
            "2021-12-16",
            "2022-02-16",
            "2022-07-16",
            "2022-12-16",
            "2023-01-18",
            "2023-02-16",
            "2023-07-16",
            "2024-02-16",
            "2024-05-16",
            "2024-09-16",
            "2025-02-16",
            "2025-05-28",
            "2025-09-16",
            "2026-05-06",
            "2026-09-16",
            "2026-12-14",
        )
    ]


def run(collector, store, jobs, output, *, seeds=(), pilot=False):
    output = Path(output)
    old = json.loads(output.read_bytes()) if output.exists() else {"rows": []}
    rows = {(r["day"], r["product"]): r for r in old["rows"]}
    hints = list(seeds) + [
        dict(day=r["day"], product=r["product"], offset=r["card_start"])
        for r in rows.values()
        if r["usable"]
    ]
    started = time.monotonic()
    for day, product in sorted(jobs):
        if (str(day), product) in rows:
            continue
        same = [h for h in hints if h["product"] == product]
        nearest = (
            min(same, key=lambda h: abs((date.fromisoformat(h["day"]) - day).days))
            if same
            else None
        )
        row = choose_day(collector, store, product, day, nearest["offset"] if nearest else None)
        rows[str(day), product] = row
        if row["usable"]:
            hints.append(dict(day=str(day), product=product, offset=row["card_start"]))
        report = dict(rows=[rows[k] for k in sorted(rows)], counts=collector.counts())
        report["summary"] = summarize(report["rows"])
        atomic_json(output, report)
        enforce_stops(report["summary"])
        print(json.dumps(row), flush=True)
    elapsed, after = time.monotonic() - started, collector.counts()
    if pilot:
        factor = (2 * len(target_dates())) / len(jobs)
        measured_requests, measured_bytes, measured_seconds = 0, 0, 0.0
        excluded_requests, excluded_bytes = 0, 0
        faulty_keys = {
            f"blend.20261213/{h}/text/blend_{p}tx.t{h}z"
            for p, hours in (("nbp", ("13", "07")), ("nbs", ("17", "16", "15")))
            for h in hours
        }
        pilot_object_dates = {(d - timedelta(days=1)).strftime("%Y%m%d") for d, _p in jobs}
        for _path, response in Store(collector.raw_root).iter_nbm_raw():
            url = urlsplit(response["url"])
            key = parse_qs(url.query).get("prefix", [url.path.lstrip("/")])[0]
            if not key.startswith("blend.") or key[6:14] not in pilot_object_dates:
                continue
            faulty = response["range"] and response["url"].split(".com/", 1)[1] in faulty_keys
            if faulty:
                excluded_requests += 1
                excluded_bytes += response["body_size"]
                continue
            measured_requests += 1
            measured_bytes += response["body_size"]
            measured_seconds += (
                datetime.fromisoformat(response["received_at"])
                - datetime.fromisoformat(response["requested_at"])
            ).total_seconds()
        projection = dict(
            pilot_files=len(jobs),
            resume_elapsed_seconds=elapsed,
            measured_requests=measured_requests,
            measured_bytes=measured_bytes,
            measured_request_seconds=measured_seconds,
            excluded_faulty_requests=excluded_requests,
            excluded_faulty_bytes=excluded_bytes,
            projected_requests=measured_requests * factor,
            projected_bytes=measured_bytes * factor,
            projected_sequential_request_seconds=measured_seconds * factor,
            already_downloaded_bytes=after["bytes"],
            projected_total_reserved_bytes=measured_bytes * factor + after["reserved_bytes"],
        )
        atomic_json(output.with_name("pilot-projection.json"), projection)
        print(json.dumps(projection), flush=True)
        if projection["projected_total_reserved_bytes"] >= collector.byte_cap:
            raise RuntimeError("STOP: pilot projects downloads above ten GB")
    return [rows[k] for k in sorted(rows)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("raw-root", "state-root", "store", "output", "seeds"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    collector = NBMTextCollector(args.raw_root, args.state_root)
    days = pilot_dates() if args.pilot else target_dates()
    jobs = [(d, p) for d in days for p in CYCLES]
    rows = run(
        collector,
        Store(args.store),
        jobs,
        args.output,
        seeds=json.loads(args.seeds.read_bytes()),
        pilot=args.pilot,
    )
    assert len(rows) == len(jobs)


if __name__ == "__main__":
    main()
