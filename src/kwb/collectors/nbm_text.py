"""Lossless, resumable public S3 range acquisition, with a shared byte budget.

S3 Range/If-Match: https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html
No authenticated requests or whole-file GETs are made.
"""

import base64
import gzip
import hashlib
import json
import random
import sqlite3
import threading
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from kwb.ops.download_budget import TaskDiskBudget
from kwb.parse.nbm_text import HEADER, CardNotIsolated, isolate_card
from kwb.schemas import NBMTextObject, NBMTextRaw
from kwb.store import atomic_json

BASE = "https://noaa-nbm-grib2-pds.s3.amazonaws.com/"
NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
BYTE_CAP = 10_000_000_000
SEARCH_CAP = 6_000_000
OBJECT_SEARCH_CAP = 15_000_000


class ObjectChanged(ValueError):
    """Relist and re-evaluate availability before reading a changed object."""


class NBMTextCollector:
    def __init__(
        self,
        raw_root,
        state_root,
        *,
        max_workers=8,
        open_url=urlopen,
        sleep=time.sleep,
        byte_cap=BYTE_CAP,
    ):
        if not 1 <= max_workers <= 8:
            raise ValueError("NBM concurrency must be between one and eight")
        self.raw_root, self.state_root = Path(raw_root), Path(state_root)
        self.raw_root.mkdir(parents=True, exist_ok=True)
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.open_url, self.sleep, self.byte_cap = open_url, sleep, byte_cap
        self.gate, self.lock = threading.Semaphore(max_workers), threading.Lock()
        self.budget = TaskDiskBudget.from_environment()
        self.db = sqlite3.connect(
            self.state_root / "requests.sqlite",
            check_same_thread=False,
            isolation_level=None,
            timeout=60,
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, "
            "identity TEXT, reserved INTEGER, bytes INTEGER, status INTEGER, path TEXT)"
        )
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(attempts)")}
        for column, kind in (
            ("object_key", "TEXT"),
            ("station", "TEXT"),
            ("range_start", "INTEGER"),
            ("range_end", "INTEGER"),
        ):
            if column not in columns:
                self.db.execute(f"ALTER TABLE attempts ADD COLUMN {column} {kind}")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS external_object_reads "
            "(source TEXT PRIMARY KEY, object_key TEXT, bytes INTEGER)"
        )
        self.reconcile()
        self.offset_hints = []
        self.station_hints = []
        for path in (self.state_root / "cards").glob("*.json"):
            record = NBMTextRaw.model_validate_json(path.read_bytes())
            station = path.name.split("-", 1)[0] if "-" in path.name else "KNYC"
            _card, offset, _end = isolate_card(
                base64.b64decode(record.body_base64),
                at_object_end=record.range_end + 1 == record.object.object_size,
                station=station,
            )
            self.station_hints.append(
                (
                    station,
                    record.object.product,
                    record.object.cycle_at,
                    record.range_start + offset,
                )
            )
            if station != "KNYC":
                continue
            self.offset_hints.append(
                (record.object.product, record.object.cycle_at, record.range_start + offset)
            )

    def reconcile(self):
        # Raw publication precedes completion marking. Recover that crash without GETs.
        for path in self.raw_root.glob("*/*.json.gz"):
            with gzip.open(path, "rt") as stream:
                saved = json.load(stream)
            with self.lock:
                self.db.execute(
                    "UPDATE attempts SET path=?, bytes=?, reserved=?, status=? "
                    "WHERE id=? AND path IS NULL",
                    (
                        str(path),
                        saved["body_size"],
                        saved["body_size"],
                        saved["status"],
                        saved["attempt_id"],
                    ),
                )

                if saved["range"]:
                    self.db.execute(
                        "UPDATE attempts SET object_key=?,station=COALESCE(station,'KNYC'),"
                        "range_start=?,range_end=? WHERE id=?",
                        (saved["url"].split(".com/", 1)[1], *saved["range"], saved["attempt_id"]),
                    )
        for path in (self.state_root / "transport-errors").glob("*.json"):
            error = json.loads(path.read_text())
            if error["url"].startswith(BASE) and "?" not in error["url"]:
                self.db.execute(
                    "UPDATE attempts SET object_key=?,station=COALESCE(station,'KNYC') WHERE id=?",
                    (error["url"].removeprefix(BASE), error["attempt"]),
                )

    def counts(self):
        with self.lock:
            row = self.db.execute(
                "SELECT COUNT(*),COALESCE(SUM(bytes),0),COALESCE(SUM(reserved),0) FROM attempts"
            ).fetchone()
        return dict(zip(("requests", "bytes", "reserved_bytes"), row, strict=True))

    def request(
        self, url, *, byte_range=None, etag=None, limit=100_000, station="KNYC", object_size=None
    ):
        identity = hashlib.sha256(json.dumps([url, byte_range, etag]).encode()).hexdigest()
        with self.gate:
            with self.lock:
                old = self.db.execute(
                    "SELECT path FROM attempts WHERE identity=? "
                    "AND status IN (200,206) AND path IS NOT NULL ORDER BY id",
                    (identity,),
                ).fetchone()
                if old:
                    with gzip.open(old[0], "rt") as stream:
                        return json.load(stream)
            for retry in range(6):
                with self.lock:
                    self.db.execute("BEGIN IMMEDIATE")
                    used = self.db.execute(
                        "SELECT COALESCE(SUM(reserved),0) FROM attempts"
                    ).fetchone()[0]
                    if used + limit + 1 > self.byte_cap:
                        self.db.rollback()
                        raise RuntimeError("NBM cumulative download cap would be exceeded")
                    object_key = url.removeprefix(BASE) if byte_range else None
                    if byte_range:
                        spent = self.db.execute(
                            "SELECT COALESCE(SUM(reserved),0) FROM attempts WHERE object_key=?",
                            (object_key,),
                        ).fetchone()[0]
                        spent += self.db.execute(
                            "SELECT COALESCE(SUM(bytes),0) FROM external_object_reads "
                            "WHERE object_key=?",
                            (object_key,),
                        ).fetchone()[0]
                        station_spent = self.db.execute(
                            "SELECT COALESCE(SUM(reserved),0) FROM attempts "
                            "WHERE object_key=? AND station=?",
                            (object_key, station),
                        ).fetchone()[0]
                        if station_spent + limit + 1 > SEARCH_CAP:
                            self.db.rollback()
                            raise CardNotIsolated("six MB per-station/object search cap reached")
                        if spent + limit + 1 > OBJECT_SEARCH_CAP:
                            self.db.rollback()
                            raise CardNotIsolated("fifteen MB aggregate object search cap reached")
                    if byte_range and object_size is not None:
                        covered = self.db.execute(
                            "SELECT range_start,range_end FROM attempts WHERE object_key=? "
                            "AND range_start IS NOT NULL AND (status=206 OR status IS NULL)",
                            (object_key,),
                        ).fetchall()
                        merged = []
                        for left, right in sorted(covered + [byte_range]):
                            if merged and left <= merged[-1][1] + 1:
                                merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                            else:
                                merged.append((left, right))
                        if merged == [(0, object_size - 1)]:
                            self.db.rollback()
                            raise CardNotIsolated(
                                "aggregate search would read the whole file in pieces"
                            )
                    attempt = self.db.execute(
                        "INSERT INTO attempts(identity,reserved,object_key,station,"
                        "range_start,range_end) "
                        "VALUES(?,?,?,?,?,?)",
                        (
                            identity,
                            limit + 1,
                            object_key,
                            station,
                            byte_range[0] if byte_range else None,
                            byte_range[1] if byte_range else None,
                        ),
                    ).lastrowid
                    self.db.commit()
                headers = {
                    "User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"
                }
                if byte_range:
                    headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
                    headers["If-Match"] = etag
                if self.budget:
                    self.budget.check(3 * (limit + 1))
                requested = datetime.now(UTC)
                try:
                    try:
                        response = self.open_url(Request(url, headers=headers), timeout=30)
                    except HTTPError as error:
                        response = error
                    with response:
                        body = response.read(limit + 1)
                        metadata = {k.lower(): v for k, v in response.headers.items()}
                        status = response.status
                    received = datetime.now(UTC)
                    if len(body) > limit:
                        raise ValueError("HTTP body exceeds reserved response size")
                    saved = dict(
                        attempt_id=attempt,
                        url=url,
                        range=byte_range,
                        etag=etag,
                        requested_at=requested.isoformat(),
                        received_at=received.isoformat(),
                        status=status,
                        headers=metadata,
                        body_base64=base64.b64encode(body).decode(),
                        body_size=len(body),
                        source_sha256=hashlib.sha256(body).hexdigest(),
                    )
                    path = self.raw_root / received.strftime("%Y-%m-%d/%Y-%m-%dT%H%M%S.%fZ.json.gz")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temp = path.with_suffix(".partial")
                    with gzip.open(temp, "wt") as stream:
                        json.dump(saved, stream)
                    temp.replace(path)
                    with self.lock:
                        self.db.execute(
                            "UPDATE attempts SET path=?,bytes=?,reserved=?,status=? WHERE id=?",
                            (str(path), len(body), len(body), status, attempt),
                        )
                except (URLError, TimeoutError, ConnectionError) as error:
                    # No synthetic response. Keep the reservation for unknown partial reads.
                    atomic_json(
                        self.state_root / "transport-errors" / f"{attempt}.json",
                        {"attempt": attempt, "url": url, "error": str(error)},
                    )
                    if retry == 5:
                        raise
                    self.sleep(min(2**retry, 30) + random.random())
                    continue
                if status == 503:
                    self.sleep(min(2**retry, 30) + random.random())
                    continue
                if status == 412:
                    raise ObjectChanged("S3 If-Match rejected the listed ETag")
                if status not in {200, 206}:
                    raise ValueError(f"S3 returned HTTP {status}")
                if byte_range and status != 206:
                    raise ValueError("S3 ignored Range")
                return saved
        raise RuntimeError("S3 503 retry limit reached")

    def object_info(self, product, cycle):
        key = (
            cycle.strftime("blend.%Y%m%d/%H/text/blend_")
            + product.lower()
            + cycle.strftime("tx.t%Hz")
        )
        query = urlencode({"list-type": "2", "prefix": key, "max-keys": "1000"})
        saved = self.request(BASE + "?" + query)
        tree = ET.fromstring(base64.b64decode(saved["body_base64"]))
        if tree.findtext("s:IsTruncated", namespaces=NS) != "false":
            raise ValueError("Exact-key listing unexpectedly paginated")
        found = [
            entry
            for entry in tree.findall("s:Contents", NS)
            if entry.findtext("s:Key", namespaces=NS) == key
        ]
        if not found:
            return None
        if len(found) != 1:
            raise ValueError("Ambiguous exact-key listing")
        entry = found[0]
        return NBMTextObject(
            bucket="noaa-nbm-grib2-pds",
            key=key,
            product=product,
            cycle_at=cycle,
            etag=entry.findtext("s:ETag", namespaces=NS),
            object_size=int(entry.findtext("s:Size", namespaces=NS)),
            last_modified=entry.findtext("s:LastModified", namespaces=NS),
        )

    def read_range(self, obj, start, end, *, station="KNYC"):
        if (
            start < 0
            or end >= obj.object_size
            or end < start
            or (start == 0 and end + 1 == obj.object_size)
        ):
            raise ValueError("Invalid or whole-file range")
        saved = self.request(
            BASE + obj.key,
            byte_range=(start, end),
            etag=obj.etag,
            limit=end - start + 1,
            station=station,
            object_size=obj.object_size,
        )
        headers = saved["headers"]
        if (
            headers.get("etag") != obj.etag
            or parsedate_to_datetime(headers["last-modified"]) != obj.last_modified
            or headers.get("content-range") != f"bytes {start}-{end}/{obj.object_size}"
            or saved["body_size"] != end - start + 1
        ):
            raise ObjectChanged("S3 range metadata disagrees with listed object")
        return NBMTextRaw(
            object=obj,
            requested_at=saved["requested_at"],
            received_at=saved["received_at"],
            http_status=saved["status"],
            headers=headers,
            range_start=start,
            range_end=end,
            body_base64=saved["body_base64"],
            source_sha256=saved["source_sha256"],
        )

    def fetch_card(
        self,
        obj: NBMTextObject,
        *,
        hint_offset: int | None = None,
        station="KNYC",
        secondary_offsets=(),
    ) -> NBMTextRaw:
        identity = hashlib.sha256((obj.key + obj.etag).encode()).hexdigest()
        if station != "KNYC":
            identity = station + "-" + identity
        complete = self.state_root / "cards" / (identity + ".json")
        if complete.exists():
            return NBMTextRaw.model_validate_json(complete.read_bytes())
        hint = hint_offset if hint_offset is not None else int(obj.object_size * 0.64)
        tried = set()
        searched = 0
        covered = []
        windows = [
            (max(0, hint - radius // 2), min(obj.object_size - 1, hint + radius // 2 - 1))
            for radius in (16384, 65536, 262144, 1048576)
        ]

        def attempt(start, end):
            nonlocal searched
            if (start, end) in tried or start == 0 and end + 1 == obj.object_size:
                return None, []
            if searched + end - start + 1 > SEARCH_CAP:
                raise CardNotIsolated("six MB per-object search cap reached")
            merged = []
            for left, right in sorted(covered + [(start, end)]):
                if merged and left <= merged[-1][1] + 1:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                else:
                    merged.append((left, right))
            if merged == [(0, obj.object_size - 1)]:
                raise CardNotIsolated("search would read the whole file in pieces")
            covered[:] = merged
            searched += end - start + 1
            tried.add((start, end))
            raw = (
                self.read_range(obj, start, end)
                if station == "KNYC"
                else self.read_range(obj, start, end, station=station)
            )
            body = base64.b64decode(raw.body_base64)
            try:
                _card, offset, _end = isolate_card(
                    body, at_object_end=end + 1 == obj.object_size, station=station
                )
            except CardNotIsolated:
                return None, list(HEADER.finditer(body))
            atomic_json(complete, raw.model_dump(mode="json"))
            self.station_hints.append(
                (station, obj.product, obj.cycle_at, raw.range_start + offset)
            )
            if station == "KNYC":
                self.offset_hints.append((obj.product, obj.cycle_at, raw.range_start + offset))
            return raw, []

        if secondary_offsets:
            # Honor the preferred nearest paired seed first, then the closest
            # completed absolute position, before other observed paired distances.
            raw, _ = attempt(*windows[0])
            if raw is not None:
                return raw
            completed = sorted(
                (h for h in self.station_hints if h[0] == station and h[1] == obj.product),
                key=lambda h: abs((h[2] - obj.cycle_at).total_seconds()),
            )
            alternatives = ([completed[0][3]] if completed else []) + list(secondary_offsets)
            for position in alternatives[:13]:
                raw, _ = attempt(max(0, position - 8192), min(obj.object_size - 1, position + 8191))
                if raw is not None:
                    return raw
        for start, end in windows:
            raw, _ = attempt(start, end)
            if raw is not None:
                return raw
        # Other completed same-product offsets help across layout changes. They
        # are byte-location hints only; version metadata never selects an input.
        alternatives = sorted(
            (
                (h[1], h[2], h[3])
                for h in list(self.station_hints)
                if h[0] == station and h[1] == obj.product
            ),
            key=lambda h: abs((h[1] - obj.cycle_at).total_seconds()),
        )
        seen_offsets = set()
        for _product, _cycle, position in alternatives:
            if position in seen_offsets:
                continue
            seen_offsets.add(position)
            start, end = max(0, position - 8192), min(obj.object_size - 1, position + 8191)
            raw, _ = attempt(start, end)
            if raw is not None:
                return raw
            if len(seen_offsets) == 12:
                break
        # Lexical bisection is only an acceleration hint, never proof of absence.
        # Real files can be unsorted; a failed hint proceeds to exhaustive ranges.
        low, high = 0, obj.object_size - 1
        for _ in range(16):
            middle = (low + high) // 2
            start, end = max(0, middle - 8192), min(obj.object_size - 1, middle + 8191)
            raw, headers = attempt(start, end)
            if raw is not None:
                return raw
            if not headers:
                break
            if all(h[1] < station.encode("ascii") for h in headers):
                low = end + 1
            elif all(h[1] > station.encode("ascii") for h in headers):
                high = start - 1
            else:
                break
            if low > high:
                break
        # Bounded overlapping chunks are independent of station ordering.
        starts = sorted(
            range(0, obj.object_size, 245760), key=lambda start: abs(start + 131072 - hint)
        )
        for start in starts:
            end = min(start + 262143, obj.object_size - 1)
            raw, _ = attempt(start, end)
            if raw is not None:
                return raw
        raise CardNotIsolated("range search could not isolate exactly one complete KNYC card")
