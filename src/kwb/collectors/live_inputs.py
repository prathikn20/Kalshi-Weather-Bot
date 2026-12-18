"""Bounded live acquisition, using the frozen parsers and modeled availability.

Public NOAA S3: unsigned LIST/GET/Range/If-Match. IEM CLI: station/year GET.
No numeric provider quota is documented; existing client throttles are retained.
"""

import base64
import gzip
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

from kwb.collectors.climate import URL, ClimateCollector
from kwb.collectors.nbm_text import NBMTextCollector
from kwb.collectors.ndfd_cache import NDFDCache
from kwb.forecast.baselines import decision_time
from kwb.forecast.neural.config import STATIONS
from kwb.ops.live_budget import LiveDiskBudget
from kwb.ops.ndfd_backfill import stored_rows
from kwb.parse.climate import parse as parse_climate
from kwb.parse.nbm_text import CardNotIsolated, MissingInput, isolate_card, parse_card
from kwb.parse.ndfd import NoQualifyingIssuance, select_forecast
from kwb.parse.ndfd_decode import decode_grib
from kwb.schemas import LiveHistoryBatch, utc_timestamp
from kwb.stations import get_station
from kwb.store import LiveHistoryStore, Store, StoreError, aware_utc, read_envelopes, strict_json


def collect_labels(now, scratch):
    # A fresh directory on every invocation forces a current annual response.
    now = aware_utc(now)
    scratch = Path(scratch) / "cli" / now.strftime("%Y%m%dT%H%M%S%fZ")
    rows, evidence, warnings = [], [], []
    for station in STATIONS:
        raw = scratch / station / "raw"
        collector = ClimateCollector(raw)
        collector.budget = LiveDiskBudget(scratch)
        paths = collector.collect(station, sorted({now.year, (now - timedelta(days=12)).year}))
        store = Store(scratch / station / "parsed")
        for path in paths:
            envelopes, _ = read_envelopes([path], source="iem_cli")
            if len(envelopes) != 1:
                raise StoreError("Expected one CLI envelope")
            env = envelopes[0].envelope
            payload = strict_json(env.body)
            year = env.request_params.get("year")
            if isinstance(payload, dict) and payload.get("results") == []:
                if (
                    env.http_status != 200
                    or env.request_url != URL
                    or type(year) is not int
                    or env.request_params != {"station": station, "year": year}
                    or set(payload) - {"results", "generated_at"}
                ):
                    raise StoreError("Invalid empty CLI response boundary")
                if "generated_at" in payload:
                    utc_timestamp(payload["generated_at"])
                if year != now.year or now.month != 1 or not 1 <= now.day <= 5:
                    raise StoreError("Unexpected empty CLI archive")
                warnings.append(
                    dict(
                        kind="no reports yet",
                        station=station,
                        year=year,
                        observed_at=now.isoformat(),
                    )
                )
                continue
            parse_climate([path], store, station=station)
        rows.extend(store.get_climate_issuances(station, now))
        evidence.extend(
            dict(
                station=station,
                size=p.stat().st_size,
                sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
            )
            for p in paths
        )
    from kwb.ops.live_warnings import warning_files

    warning_files(warnings)
    return LiveHistoryBatch(climate=tuple(rows)), dict(responses=evidence, warnings=warnings)


def archive_cache_response(scratch, path, body, headers, received):
    """Raw first for NDFD bodies, including binary GRIB and listing XML."""
    relative = path.relative_to(scratch)
    output = scratch / "raw/ndfd" / received.date().isoformat()
    output.mkdir(parents=True, exist_ok=True)
    envelope = dict(
        path=str(relative),
        headers=headers,
        received_at=received.isoformat(),
        body_base64=base64.b64encode(body).decode(),
    )
    target = output / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
    with target.open("xb") as stream:
        stream.write(gzip.compress(json.dumps(envelope).encode(), mtime=0))


def collect(day, now, old, scratch):
    from kwb.ops.live_log import encoded, select_batch, sha

    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    labels, cli_evidence = collect_labels(now, scratch)
    ndfd_store = Store(scratch / "parsed-ndfd")
    nbm_store = Store(scratch / "parsed-nbm")
    collector = NBMTextCollector(
        scratch / "raw/nbm_text", scratch / "nbm-state", byte_cap=150_000_000
    )
    cache = NDFDCache(scratch / "ndfd")
    budget = LiveDiskBudget(scratch)
    collector.budget = budget
    budget.check(150_000_000)
    # Preserve exact responses BEFORE the existing cache parses listings/GRIB.
    original_get = cache.http.get

    def raw_get(url):
        budget.check(40_000_000)
        body, headers, received = original_get(url)
        archive_cache_response(
            scratch, scratch / "requests" / sha(url.encode()), body, headers, received
        )
        return body, headers, received

    cache.http.get = raw_get
    lag_record = scratch / "lag.json"
    lag_record.write_bytes(encoded(dict(lag_seconds=900, basis="frozen measured NDFD lag")))
    known = {r.target_date for s in STATIONS for r in old.get_forecasts(s, now)}
    # Startup gap is training-only, never replayed into the live cohort.
    first = max(date(2026, 12, 15), max(known, default=date(2026, 12, 14)) + timedelta(days=1))
    days = [first + timedelta(days=i) for i in range(max(0, (day - first).days) + 1)]
    if day not in days:
        days.append(day)
    if len(days) > 14:
        raise RuntimeError("STOP: startup input gap exceeds bounded 14-day acquisition")
    objects_evidence, cards, missing = [], [], []
    for target in days:
        cutoff = decision_time(target)
        objects = cache.list_objects(
            target - timedelta(days=1), target - timedelta(days=1), snapshot=str(target)
        )
        candidates = sorted(
            (
                o
                for o in objects
                if o.key.rsplit("/", 1)[-1].startswith("YGUZ98_KWBN_")
                and o.filename_time + timedelta(seconds=900) <= cutoff
            ),
            key=lambda o: (o.filename_time, o.key),
            reverse=True,
        )[:3]
        pending = set(STATIONS)
        for obj in candidates:
            path = cache.fetch_object(obj)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            failures = []
            points = list(
                decode_grib(
                    path,
                    obj,
                    [get_station(s) for s in sorted(pending)],
                    lag=timedelta(seconds=900),
                    native_failures=failures,
                )
            )
            # Fail loud about a reconstruction failure at its station; no synthetic value.
            for failure in failures:
                missing.append(failure)
                pending.discard(failure["station"])
            for station in sorted(pending.copy()):
                try:
                    point = select_forecast(
                        points, station, target, cutoff, lag=timedelta(seconds=900)
                    )
                except NoQualifyingIssuance:
                    continue
                ndfd_store.publish_forecasts(
                    stored_rows([point], 900, lag_record, sha(lag_record.read_bytes()), digest)
                )
                pending.remove(station)
            objects_evidence.append(
                dict(
                    key=obj.key,
                    etag=obj.etag,
                    size=obj.size,
                    sha256=digest,
                    available_at=(obj.filename_time + timedelta(seconds=900)).isoformat(),
                )
            )
            if not pending:
                break
        for product, hours in (("NBP", (13, 7)), ("NBS", (17, 16, 15, 14, 13, 12))):
            pending = set(STATIONS)
            for hour in hours:
                obj = collector.object_info(product, cutoff.replace(hour=hour))
                if obj is None or obj.last_modified + timedelta(minutes=5) > cutoff:
                    continue
                for station in sorted(pending.copy()):
                    try:
                        previous = (
                            old.get_nbp_forecasts if product == "NBP" else old.get_nbs_forecasts
                        )(station, now)
                        nearest = max(previous, key=lambda r: r.cycle_at, default=None)
                        hint = nearest.card_start if nearest else None
                        raw = collector.fetch_card(obj, station=station, hint_offset=hint)
                        row = parse_card(raw, target, station=station)
                    except (CardNotIsolated, MissingInput) as error:
                        missing.append(
                            dict(
                                station=station, day=str(target), product=product, reason=str(error)
                            )
                        )
                        continue
                    nbm_store.publish_nbm_text([row])
                    body = base64.b64decode(raw.body_base64)
                    card, _, _ = isolate_card(
                        body, at_object_end=raw.range_end + 1 == obj.object_size, station=station
                    )
                    cards.append(
                        dict(
                            station=station,
                            day=str(target),
                            object=obj.model_dump(mode="json"),
                            card_base64=base64.b64encode(card).decode(),
                            card_sha256=sha(card),
                        )
                    )
                    pending.remove(station)
                if not pending:
                    break

    class Combined:
        get_forecasts = ndfd_store.get_forecasts
        get_nbp_forecasts = nbm_store.get_nbp_forecasts
        get_nbs_forecasts = nbm_store.get_nbs_forecasts

        def get_climate_issuances(self, station, as_of):
            return [r for r in labels.climate if r.station == station and r.available_at <= as_of]

    batch = select_batch(Combined(), days, now)
    # Inspect repeated product identities before removing previously stored rows.
    current = LiveHistoryStore(batches=(*old.batches, labels))
    cli_evidence["warnings"].extend(current.warnings)
    # Annual histories already in the seed must not be appended again.
    identities = {(r.station, r.target_date, r.product_id) for r in old.climate_rows}
    batch = batch.model_copy(
        update={
            "climate": tuple(
                r
                for r in batch.climate
                if (r.station, r.target_date, r.product_id) not in identities
            )
        }
    )
    cache.close()
    evidence = dict(objects=objects_evidence, cards=cards, cli=cli_evidence, missing=missing)
    return batch, evidence, len(list((scratch / "raw").rglob("*json.gz")))
