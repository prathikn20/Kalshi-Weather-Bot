"""Fixed-width NOAA station text cards; times, never positions, identify highs.

Layouts: https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.1
NBP has three-character cells separated by a space or pipe; NBS has contiguous
three-character cells. The complete card, including uninterpreted rows, is kept.
"""

import base64
import hashlib
import re
from datetime import UTC, date, datetime, timedelta

from kwb.schemas import NBMTextRaw, NBPForecast, NBSForecast

HEADER = re.compile(
    rb"^ ([A-Z0-9]{4}) +NBM(?: +((?!NB[PS]\b)[^ \r\n]+))? +(NB[PS]) GUIDANCE +"
    rb"([0-9]{1,2}/[0-9]{1,2}/[0-9]{4}) +([0-9]{4}) UTC[^\r\n]*\r?\n",
    re.M,
)


class CardNotIsolated(ValueError):
    """A range does not contain exactly one complete KNYC card."""


class MissingInput(ValueError):
    """A documented missing cell or row makes this product unusable."""


def isolate_card(body, *, at_object_end=False, station="KNYC"):
    headers = list(HEADER.finditer(body))
    matches = [(i, h) for i, h in enumerate(headers) if h[1] == station.encode("ascii")]
    if len(matches) != 1:
        raise CardNotIsolated("range does not contain exactly one KNYC header")
    i, header = matches[0]
    if i + 1 < len(headers):
        end = headers[i + 1].start()
    elif at_object_end:
        end = len(body)
    else:
        raise CardNotIsolated("range lacks the complete card's following boundary")
    return body[header.start() : end], header.start(), end


def cell(line, start):
    value = line[start : start + 3]
    if len(value) != 3:
        raise ValueError("Truncated fixed-width cell")
    if not value.strip():
        raise MissingInput("blank required cell")
    if re.fullmatch(rb" *-?[0-9]+", value) is None:
        raise ValueError(f"Undocumented fixed-width cell {value!r}")
    number = int(value)
    if number in {-99, 999}:
        raise MissingInput("missing-code required cell")
    return number


def parse_card(raw: NBMTextRaw, target_date: date, *, station="KNYC") -> NBPForecast | NBSForecast:
    body = base64.b64decode(raw.body_base64, validate=True)
    if hashlib.sha256(body).hexdigest() != raw.source_sha256:
        raise ValueError("Range body hash disagrees")
    expected_station = station
    card, start, end = isolate_card(
        body, at_object_end=raw.range_end + 1 == raw.object.object_size, station=expected_station
    )
    header = HEADER.match(card)
    station, token, product, day, hour = [
        g.decode() if g is not None else None for g in header.groups()
    ]
    if token is not None and re.fullmatch(r"V[0-9]+\.[0-9]+", token) is None:
        raise ValueError("Malformed printed header version")
    version = token[1:] if token is not None else None
    cycle = datetime.strptime(day + " " + hour, "%m/%d/%Y %H%M").replace(tzinfo=UTC)
    if station != expected_station or product != raw.object.product or cycle != raw.object.cycle_at:
        raise ValueError("Card header disagrees with object key")
    lines = card.splitlines()
    rows = {}
    for line in lines[1:]:
        parts = line.split(maxsplit=1)
        if not parts:
            continue
        name = parts[0].decode("ascii")
        if name in rows:
            raise ValueError("Duplicate card row")
        rows[name] = line
    if "FHR" not in rows or "UTC" not in rows:
        raise ValueError("Truncated card lacks time rows")
    width, first, count = (4, 7, 18) if product == "NBP" else (3, 5, 23)
    times = {}
    for index in range(count):
        pos = first + width * index
        lead = cell(rows["FHR"], pos)
        valid = cycle + timedelta(hours=lead)
        if cell(rows["UTC"], pos) != valid.hour or valid in times:
            raise ValueError("UTC column disagrees with forecast hour")
        times[valid] = pos
    midnight = datetime.combine(target_date, datetime.min.time(), UTC)
    high_time = midnight + timedelta(days=1)
    if high_time not in times:
        raise MissingInput("required high valid time absent")

    def required(name, valid):
        if name not in rows:
            raise MissingInput(f"missing required row {name}")
        if valid not in times:
            raise MissingInput(f"missing required time {valid.isoformat()}")
        return cell(rows[name], times[valid])

    common = dict(
        **raw.object.model_dump(),
        station=station,
        target_date=target_date,
        header_version=version,
        header_version_missing=version is None,
        original_header_base64=base64.b64encode(header[0]).decode(),
        requested_at=raw.requested_at,
        received_at=raw.received_at,
        available_at=raw.object.last_modified + timedelta(minutes=5),
        availability_basis="s3_last_modified_plus_5m",
        source_id=(
            "survey-archive-receipt-missing:" + raw.archive_source_sha256
            if raw.original_client_receipt_missing
            else raw.source_sha256
        ),
        source_sha256=raw.source_sha256,
        card_start=raw.range_start + start,
        card_end=raw.range_start + end - 1,
        card_sha256=hashlib.sha256(card).hexdigest(),
        high_valid_at=high_time,
        period_start=midnight + timedelta(hours=12),
        period_end=midnight + timedelta(hours=30),
    )
    if product == "NBP":
        return NBPForecast(
            **common,
            **{
                name.lower(): required(name, high_time)
                for name in ("TXNMN", "TXNSD", "TXNP1", "TXNP2", "TXNP5", "TXNP7", "TXNP9")
            },
        )
    values = {"txn": required("TXN", high_time), "xnd": required("XND", high_time)}
    for hour in (6, 9, 12):
        valid = midnight + timedelta(hours=hour)
        values[f"tmp_{hour:02}"] = required("TMP", valid)
        values[f"tmp_{hour:02}_valid_at"] = valid
    return NBSForecast(**common, **values)


def replay(raw_store, output_store, *, collector=None, station="KNYC"):
    """Reconstruct every complete archived card; incomplete search ranges stay raw."""
    from email.utils import parsedate_to_datetime

    from kwb.schemas import NBMTextObject

    parsed, skipped = 0, 0
    completed = set()
    for _path, saved in raw_store.iter_nbm_raw():
        if not saved["range"] or saved["status"] != 206:
            continue
        body = base64.b64decode(saved["body_base64"])
        start, end = saved["range"]
        size = int(saved["headers"]["content-range"].split("/")[1])
        try:
            isolate_card(body, at_object_end=end + 1 == size, station=station)
        except CardNotIsolated:
            skipped += 1
            continue
        key = saved["url"].split(".com/", 1)[1]
        cycle = datetime.strptime(key[6:14] + key[15:17], "%Y%m%d%H").replace(tzinfo=UTC)
        obj = NBMTextObject(
            bucket="noaa-nbm-grib2-pds",
            key=key,
            product="NBP" if "nbptx" in key else "NBS",
            cycle_at=cycle,
            etag=saved["etag"],
            object_size=size,
            last_modified=parsedate_to_datetime(saved["headers"]["last-modified"]),
        )
        raw = NBMTextRaw(
            object=obj,
            requested_at=saved["requested_at"],
            received_at=saved["received_at"],
            http_status=saved["status"],
            headers=saved["headers"],
            range_start=start,
            range_end=end,
            body_base64=saved["body_base64"],
            source_sha256=saved["source_sha256"],
        )
        identity = (key, obj.etag)
        if identity in completed:
            continue
        try:
            row = parse_card(raw, cycle.date() + timedelta(days=1), station=station)
        except MissingInput:
            skipped += 1
            continue
        output_store.publish_nbm_text([row])
        completed.add(identity)
        if collector is not None:
            from kwb.store import atomic_json

            digest = hashlib.sha256((obj.key + obj.etag).encode()).hexdigest()
            if station != "KNYC":
                digest = station + "-" + digest
            atomic_json(
                collector.state_root / "cards" / (digest + ".json"), raw.model_dump(mode="json")
            )
        parsed += 1
    return {"parsed": parsed, "unusable_search_ranges": skipped}


def main():
    import argparse
    import json
    from pathlib import Path

    from kwb.store import Store

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_root", type=Path)
    parser.add_argument("--store", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(replay(Store(args.raw_root), Store(args.store))))


if __name__ == "__main__":
    main()
