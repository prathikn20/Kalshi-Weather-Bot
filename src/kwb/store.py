"""Raw iteration and transactional Parquet storage with point-in-time DuckDB reads.

Readers pin one manifest. Immutable shard generations are published before
its atomic replacement, so a query never combines half of a book with a new
header. Failed writes can leave unreferenced files, never visible rows.
"""

from __future__ import annotations

import base64
import csv
import fcntl
import gzip
import hashlib
import json
import os
import re
import tarfile
import uuid
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

import google_crc32c
import zstandard

from kwb.schemas import (
    ClimateHigh,
    Envelope,
    MarketCandle,
    MarketSnapshot,
    NBHForecast,
    NWSForecast,
    Observation,
    OrderBookHeader,
    OrderBookLevel,
    OrderBookSnapshot,
    Provenance,
    Settlement,
    climate_product_order,
    validate_climate_revision_types,
)

if TYPE_CHECKING:
    import pyarrow as pa

STAMP = r"\d{4}-\d{2}-\d{2}T\d{2}"
LOOSE = re.compile(STAMP + r"\d{4}\.\d{6}Z\.json\.gz")
ARCHIVE = re.compile(STAMP + r"(?:\.late-[1-9]\d*)?\.tar\.zst")
MODELS = {
    "market_snapshots": MarketSnapshot,
    "orderbook_snapshots": OrderBookHeader,
    "orderbook_levels": OrderBookLevel,
}
TABLE_MODELS = {**MODELS, "settlements": Settlement}
NULLABLE = {
    "strike_type",
    "floor_strike",
    "cap_strike",
    "lower_bound_f",
    "upper_bound_f",
    "yes_bid_size_fp",
    "yes_ask_size_fp",
    "liquidity_dollars",
    "settlement_floor_dollars",
    "settlement_bounds_type",
    "label",
}
TIMESTAMPS = {
    "available_at",
    "requested_at",
    "created_time",
    "updated_time",
    "open_time",
    "close_time",
    "settlement_ts",
}
INTEGERS = {
    "floor_strike",
    "cap_strike",
    "lower_bound_f",
    "upper_bound_f",
    "yes_level_count",
    "no_level_count",
    "level_index",
}


class StoreError(ValueError):
    """Raw or stored data cannot satisfy the storage contract."""


def strict_json(value: str | bytes):
    def object_fields(pairs):
        record = {}
        for key, item in pairs:
            if key in record:
                raise StoreError(f"Duplicate JSON field {key!r}")
            record[key] = item
        return record

    def invalid_constant(value):
        raise StoreError(f"Nonfinite JSON number {value}")

    return json.loads(
        value, parse_float=Decimal, object_pairs_hook=object_fields, parse_constant=invalid_constant
    )


@cache
def arrow_schema(model: type[Provenance]) -> pa.Schema:
    import pyarrow as pa

    fields = []
    for name in model.model_fields:
        dtype = pa.string()
        if name in TIMESTAMPS:
            dtype = pa.timestamp("us", tz="UTC")
        elif name in {"available_date", "target_date"}:
            dtype = pa.date32()
        elif name in INTEGERS:
            dtype = pa.int32()
        elif name in {"lower_inclusive", "upper_inclusive"}:
            dtype = pa.bool_()
        elif name == "price_ranges":
            dtype = pa.list_(pa.struct([(key, pa.string()) for key in ("start", "end", "step")]))
        fields.append(pa.field(name, dtype, nullable=name in NULLABLE))
    return pa.schema(fields)


def configured_series(path: Path = Path("config/nws_stations.csv")) -> frozenset[str]:
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    series = [row["series_ticker"] for row in rows]
    if (
        not series
        or len(set(series)) != len(series)
        or any(re.fullmatch(r"KX[A-Z0-9]+", item) is None for item in series)
    ):
        raise StoreError(f"{path}: expected unique configured KX series")
    return frozenset(series)


def file_checksums(path: Path) -> tuple[int, str, str]:
    """Return size, GCS's base64 CRC32C, and SHA-256 without loading the file."""
    size = 0
    crc = google_crc32c.Checksum()
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            crc.update(chunk)
            sha.update(chunk)
    return size, base64.b64encode(crc.digest()).decode("ascii"), sha.hexdigest()


def atomic_json(path: Path, value: dict) -> None:
    from kwb.ops.download_budget import TaskDiskBudget

    budget = TaskDiskBudget.from_environment()
    if budget:
        budget.check(2 * len(json.dumps(value).encode()))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class RawEnvelope:
    source_id: str
    sha256: str
    locator: str
    envelope: Envelope

    def provenance(self) -> dict:
        return {
            "source_id": self.source_id,
            "source_sha256": self.sha256,
            "requested_at": self.envelope.requested_at,
            "available_at": self.envelope.received_at,
            "available_date": self.envelope.received_at.date(),
        }


def raw_hours(paths: Iterable[Path]) -> dict[str, list[Path]]:
    hours = defaultdict(set)
    for path in paths:
        files = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in files:
            if item.is_dir():
                continue
            if item.name.startswith("."):
                continue  # Unpublished transport/compaction state is not raw history.
            if item.is_symlink() or not (
                LOOSE.fullmatch(item.name) or ARCHIVE.fullmatch(item.name)
            ):
                raise StoreError(f"{item}: unexpected raw pathname")
            if (
                re.fullmatch(r"\d{4}-\d{2}-\d{2}", item.parent.name)
                and item.parent.name != item.name[:10]
            ):
                raise StoreError(f"{item}: raw date directory disagrees with filename")
            hours[item.name[:13]].add(item)
    return {hour: sorted(files) for hour, files in sorted(hours.items())}


def _raw_members(path: Path) -> Iterator[tuple[str, bytes]]:
    if LOOSE.fullmatch(path.name):
        with gzip.open(path, "rb") as stream:
            yield path.name.removesuffix(".gz"), stream.read()
        return
    with (
        path.open("rb") as raw,
        zstandard.ZstdDecompressor().stream_reader(raw) as reader,
        tarfile.open(fileobj=reader, mode="r|") as archive,
    ):
        for info in archive:
            if (
                not info.isfile()
                or not LOOSE.fullmatch(info.name + ".gz")
                or info.name[:13] != path.name[:13]
            ):
                raise StoreError(f"{path}!{info.name}: unexpected archive member")
            with archive.extractfile(info) as member:
                yield info.name, member.read()
            archive.members.clear()
        while reader.read(64 * 1024):
            pass  # Drain the zstd frame, including its checksum.
    # stream_reader accepts a truncated frame at EOF. Check the explicit EOF
    # indicator separately so losing just the checksum/footer cannot look valid.
    decoder = zstandard.ZstdDecompressor().decompressobj()
    with path.open("rb") as stream:
        while chunk := stream.read(16 * 1024):
            if decoder.eof:
                raise StoreError(f"{path}: bytes after the zstd frame")
            decoder.decompress(chunk)
            if decoder.unused_data:
                raise StoreError(f"{path}: bytes after the zstd frame")
    if not decoder.eof:
        raise StoreError(f"{path}: truncated zstd frame")


def read_envelopes(
    paths: Iterable[Path], *, source: str = "kalshi"
) -> tuple[list[RawEnvelope], int]:
    """Read one hour, deduplicating decompressed envelope identities, not bodies."""
    if source not in {
        "kalshi",
        "kalshi_settlements",
        "ndfd",
        "iem_cli",
        "iem_asos",
        "kalshi_candles",
    }:
        raise StoreError(f"Unexpected raw source {source!r}")
    seen = {}
    duplicates = 0
    for path in paths:
        locator = str(path)
        try:
            for name, payload in _raw_members(path):
                locator = f"{path}!{name}" if ARCHIVE.fullmatch(path.name) else str(path)
                source_id = f"{source}/{name[:10]}/{name}"
                digest = hashlib.sha256(payload).hexdigest()
                if source_id in seen:
                    if seen[source_id].sha256 != digest:
                        raise StoreError("Conflicting bytes for the same envelope")
                    duplicates += 1
                    continue
                envelope = Envelope.model_validate(strict_json(payload))
                filename_time = datetime.strptime(
                    name.removesuffix(".json"), "%Y-%m-%dT%H%M%S.%fZ"
                ).replace(tzinfo=UTC)
                if envelope.received_at != filename_time:
                    raise StoreError("received_at disagrees with the raw filename")
                if envelope.requested_at > envelope.received_at:
                    raise StoreError("requested_at is later than received_at")
                seen[source_id] = RawEnvelope(source_id, digest, locator, envelope)
        except (ValueError, OSError, EOFError, tarfile.TarError, zstandard.ZstdError) as exc:
            raise StoreError(f"{locator}: {exc}") from exc
    return sorted(seen.values(), key=lambda item: item.source_id), duplicates


def aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise StoreError("Query timestamps must be timezone-aware")
    return value.astimezone(UTC)


class Store:
    def __init__(self, root: Path = Path("data/kalshi")) -> None:
        self.root = Path(root)

    def _manifest(self) -> dict:
        path = self.root / "manifest.json"
        if not path.exists():
            return {"version": 1, "hours": {}}
        manifest = json.loads(path.read_text())
        if manifest.get("version") != 1 or set(manifest) != {"version", "hours"}:
            raise StoreError(f"{path}: unsupported manifest")
        return manifest

    def _files(self, manifest: dict, table: str, as_of: datetime) -> list[str]:
        files = []
        for hour, item in sorted(manifest["hours"].items()):
            version = item.get("tables_version", 1)
            expected = MODELS if version == 1 else TABLE_MODELS
            if version not in (1, 2) or set(item["files"]) != set(expected):
                raise StoreError(f"{hour}: invalid table inventory")
            if hour[:10] <= as_of.date().isoformat() and table in expected:
                files.append(str(self.root / item["files"][table]))
        return files

    def _query(self, sql: str, params: list) -> list[dict]:
        import duckdb

        with duckdb.connect() as db:
            db.execute("SET TimeZone='UTC'")
            return db.sql(sql, params=params).to_arrow_table().to_pylist()

    def _audit_rows(self) -> Iterator[tuple[str, str, dict]]:
        """Audit-only physical inventory; scripts/tests only, never a data accessor.

        Intentionally has no as_of: verification needs every published observation,
        including future rows. Model/backtest consumers must use public accessors.
        Pin the manifest once and stream bounded batches from immutable generations.
        """
        import pyarrow.parquet as pq

        manifest = self._manifest()
        for hour, entry in sorted(manifest["hours"].items()):
            for table, relative in sorted(entry["files"].items()):
                for batch in pq.ParquetFile(self.root / relative).iter_batches(batch_size=8192):
                    for row in batch.to_pylist():
                        yield hour, table, row

    def _candle_manifest(self):
        path = self.root / "candle-manifest.json"
        manifest = json.loads(path.read_text()) if path.exists() else {"version": 1, "sources": {}}
        if set(manifest) != {"version", "sources"} or manifest["version"] != 1:
            raise StoreError("Invalid candle manifest")
        for entry in manifest["sources"].values():
            relative = Path(entry["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise StoreError("Unsafe candle shard path")
        return manifest

    def publish_market_candles(self, rows: list[MarketCandle], *, source_partition=None) -> bool:
        from kwb.ops.download_budget import TaskDiskBudget

        budget = TaskDiskBudget.from_environment()
        if budget:
            budget.check(20_000_000)
        import pyarrow as pa
        import pyarrow.parquet as pq

        if not rows:
            raise StoreError("Cannot publish empty candle shard")
        rows = sorted(
            [MarketCandle.model_validate(r.model_dump()) for r in rows],
            key=lambda r: r.end_period_at,
        )
        if len({(r.source_id, r.source_sha256, r.ticker, r.target_date) for r in rows}) != 1:
            raise StoreError("A candle shard must describe one raw response and market")
        if len({r.end_period_at for r in rows}) != len(rows):
            raise StoreError("Duplicate candle period")
        if source_partition is not None and source_partition != rows[0].ticker:
            raise StoreError("Event source partition must be the exact market ticker")
        identity = rows[0].source_id + (
            "/" + source_partition if source_partition is not None else ""
        )
        canonical = json.dumps([r.model_dump(mode="json") for r in rows], sort_keys=True).encode()
        row_sha = hashlib.sha256(canonical).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".candles.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._candle_manifest()
            if identity in manifest["sources"]:
                old = manifest["sources"][identity]
                if (
                    old["row_sha256"] != row_sha
                    or file_checksums(self.root / old["file"])[2] != old["sha256"]
                ):
                    raise StoreError("Conflicting candle source or shard bytes")
                return False
            existing = {
                r.end_period_at: r
                for r in self.get_event_candle_history(
                    rows[0].series_ticker, rows[0].target_date, datetime.max.replace(tzinfo=UTC)
                )
                if r.ticker == rows[0].ticker
            }
            for row in rows:
                old = existing.get(row.end_period_at)
                if old and (old.yes_bid_dollars, old.yes_ask_dollars) != (
                    row.yes_bid_dollars,
                    row.yes_ask_dollars,
                ):
                    raise StoreError("Overlapping candle periods disagree")
            relative = Path("candles") / (row_sha + ".parquet")
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            fields = []
            for name in MarketCandle.model_fields:
                dtype = pa.timestamp("us", tz="UTC") if name.endswith("_at") else pa.string()
                if name == "target_date":
                    dtype = pa.date32()
                if name == "period_interval":
                    dtype = pa.int64()
                fields.append(pa.field(name, dtype))
            table = pa.Table.from_pylist([r.model_dump() for r in rows], schema=pa.schema(fields))
            tmp = self.root / (str(relative) + ".tmp")
            pq.write_table(table, tmp)
            os.replace(tmp, self.root / relative)
            manifest["sources"][identity] = {
                "file": str(relative),
                "row_sha256": row_sha,
                "sha256": file_checksums(self.root / relative)[2],
                "target_date": str(rows[0].target_date),
                "source_sha256": rows[0].source_sha256,
            }
            atomic_json(self.root / "candle-manifest.json", manifest)
            return True

    def _read_candles(self, series, as_of, *, target_date=None, latest=True):
        as_of = aware_utc(as_of)
        files = [
            str(self.root / e["file"])
            for e in self._candle_manifest()["sources"].values()
            if target_date is None or e["target_date"] == str(target_date)
        ]
        if not files:
            return []
        sql = (
            "SELECT * FROM read_parquet(?, hive_partitioning=false) "
            "WHERE series_ticker = ? AND available_at <= ?"
        )
        # First deduplicate shared inclusive chunk boundaries, preserving an
        # actual raw provenance row, then optionally choose the latest period.
        sql += (
            " QUALIFY row_number() OVER (PARTITION BY ticker"
            + ("" if latest else ", end_period_at")
            + " ORDER BY end_period_at DESC, received_at DESC, source_id DESC) = 1 "
            "ORDER BY ticker, end_period_at"
        )
        return [MarketCandle.model_validate(r) for r in self._query(sql, [files, series, as_of])]

    def get_market_candles(self, series: str, as_of: datetime) -> list[MarketCandle]:
        return self._read_candles(series, as_of)

    def get_event_candles(self, series, target_date, as_of):
        return self._read_candles(series, as_of, target_date=target_date)

    def get_event_candle_history(self, series, target_date, as_of):
        return self._read_candles(series, as_of, target_date=target_date, latest=False)

    def get_event_market_history(self, series, target_date, start, as_of):
        start, as_of = aware_utc(start), aware_utc(as_of)
        if start > as_of:
            raise StoreError("History start must not be after as_of")
        manifest = self._manifest()
        manifest = {
            **manifest,
            "hours": {
                h: e
                for h, e in manifest["hours"].items()
                if start.date().isoformat() <= h[:10] <= as_of.date().isoformat()
            },
        }
        files = self._files(manifest, "market_snapshots", as_of)
        if not files:
            return []
        rows = self._query(
            "SELECT * FROM read_parquet(?, hive_partitioning=false) "
            "WHERE series_ticker = ? AND target_date = ? "
            "AND available_at >= ? AND available_at <= ? ORDER BY available_at, ticker, source_id",
            [files, series, target_date, start, as_of],
        )
        return [MarketSnapshot.model_validate(r) for r in rows]

    def get_nbm_card_raw(self, station, key, etag):
        """Read a completed raw card cache identity for parser replay only."""
        from kwb.schemas import NBMTextRaw
        from kwb.stations import get_station

        get_station(station)
        identity = hashlib.sha256((key + etag).encode()).hexdigest()
        if station != "KNYC":
            identity = station + "-" + identity
        raw = NBMTextRaw.model_validate_json(
            (self.root / "cards" / (identity + ".json")).read_bytes()
        )
        if (raw.object.key, raw.object.etag) != (key, etag):
            raise StoreError("Raw card cache identity disagrees with its object")
        return raw

    def iter_nbm_card_raw(self):
        """Yield station-qualified raw cache records, preserving legacy NYC names."""
        from kwb.schemas import NBMTextRaw

        for path in sorted((self.root / "cards").glob("*.json")):
            station = path.name.split("-", 1)[0] if "-" in path.name else "KNYC"
            raw = NBMTextRaw.model_validate_json(path.read_bytes())
            identity = hashlib.sha256((raw.object.key + raw.object.etag).encode()).hexdigest()
            expected = (station + "-" if station != "KNYC" else "") + identity + ".json"
            if path.name != expected:
                raise StoreError("Raw card cache filename disagrees with its identity")
            yield station, self.get_nbm_card_raw(station, raw.object.key, raw.object.etag)

    def iter_nbm_survey_raw(self, stations):
        """Expose retained full survey bytes without inventing absent client timestamps."""
        import base64
        import sqlite3
        from email.utils import parsedate_to_datetime

        from kwb.parse.nbm_text import HEADER
        from kwb.schemas import NBMTextObject, NBMTextRaw

        database = sqlite3.connect(
            "file:" + str(self.root / "requests.sqlite") + "?mode=ro", uri=True
        )
        try:
            for url, relative, size, headers in database.execute(
                "SELECT url,file,bytes,headers FROM requests WHERE kind='object' "
                "AND range_header IS NULL AND error IS NULL AND status=200 "
                "AND url LIKE '%/text/blend_nb%'"
            ):
                path = Path(relative)
                if path.is_absolute() or ".." in path.parts:
                    raise StoreError("Unsafe survey response path")
                body = (self.root / path).read_bytes()
                if len(body) != size:
                    raise StoreError("Survey archive body length differs from its ledger")
                key = url.split(".com/", 1)[1]
                cycle = datetime.strptime(key[6:14] + key[15:17], "%Y%m%d%H").replace(tzinfo=UTC)
                product = "NBP" if "nbptx" in key else "NBS"
                if cycle.hour not in ((13, 7) if product == "NBP" else (17, 16, 15, 14, 13, 12)):
                    continue
                hdrs = {k.lower(): v for k, v in json.loads(headers).items()}
                obj = NBMTextObject(
                    bucket="noaa-nbm-grib2-pds",
                    key=key,
                    product=product,
                    cycle_at=cycle,
                    etag=hdrs["etag"],
                    object_size=len(body),
                    last_modified=parsedate_to_datetime(hdrs["last-modified"]),
                )
                all_headers = list(HEADER.finditer(body))
                source_sha = hashlib.sha256(body).hexdigest()
                for i, header in enumerate(all_headers):
                    station = header[1].decode("ascii")
                    if station not in stations:
                        continue
                    begin = header.start()
                    end = all_headers[i + 1].end() if i + 1 < len(all_headers) else len(body)
                    excerpt = body[begin:end]
                    yield (
                        station,
                        NBMTextRaw(
                            object=obj,
                            requested_at=None,
                            received_at=None,
                            http_status=200,
                            headers=hdrs,
                            range_start=begin,
                            range_end=end - 1,
                            body_base64=base64.b64encode(excerpt).decode(),
                            source_sha256=hashlib.sha256(excerpt).hexdigest(),
                            original_client_receipt_missing=True,
                            archive_source=str((self.root / path).resolve()),
                            archive_source_sha256=source_sha,
                        ),
                    )
        finally:
            database.close()

    def iter_nbm_raw(self):
        """Replay archived range responses without direct raw reads in parsers."""
        for path in sorted(self.root.glob("*/*.json.gz")):
            with gzip.open(path, "rt") as stream:
                yield path, json.load(stream)

    def _nbm_manifest(self):
        path = self.root / "nbm-manifest.json"
        manifest = json.loads(path.read_bytes()) if path.exists() else {"version": 1, "objects": {}}
        if set(manifest) != {"version", "objects"} or manifest["version"] != 1:
            raise StoreError("Invalid NBM manifest")
        for entry in manifest["objects"].values():
            path = Path(entry["file"])
            if path.is_absolute() or ".." in path.parts:
                raise StoreError("Unsafe NBM shard path")
        return manifest

    def publish_nbm_text(self, rows):
        from kwb.ops.download_budget import TaskDiskBudget

        budget = TaskDiskBudget.from_environment()
        if budget:
            budget.check(4_000_000)
        import pyarrow as pa
        import pyarrow.parquet as pq

        from kwb.schemas import NBPForecast, NBSForecast

        if not rows or len({r.product for r in rows}) != 1:
            raise StoreError("Expected nonempty same-product NBM rows")
        model = NBPForecast if rows[0].product == "NBP" else NBSForecast
        rows = sorted(
            [model.model_validate(r.model_dump()) for r in rows],
            key=lambda r: (r.target_date, r.cycle_at, r.key, r.etag, r.station),
        )
        if len({(r.station, r.key, r.etag, r.target_date) for r in rows}) != len(rows):
            raise StoreError("Duplicate NBM row")
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".nbm.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._nbm_manifest()
            changed = False
            for row in rows:
                payload = json.dumps(row.model_dump(mode="json"), sort_keys=True).encode()
                digest = hashlib.sha256(payload).hexdigest()
                identity = row.key + "/" + row.etag + "/" + str(row.target_date)
                if row.station != "KNYC":
                    identity = row.station + "/" + identity
                if identity in manifest["objects"]:
                    old = manifest["objects"][identity]
                    if old["row_sha256"] != digest:
                        raise StoreError("Conflicting NBM rerun")
                    if file_checksums(self.root / old["file"])[2] != old["sha256"]:
                        raise StoreError("NBM shard integrity mismatch")
                    continue
                fields = []
                for name, field in model.model_fields.items():
                    dtype = pa.string()
                    if field.annotation is int:
                        dtype = pa.int64()
                    elif field.annotation is bool:
                        dtype = pa.bool_()
                    elif field.annotation is datetime or name in {"requested_at", "received_at"}:
                        dtype = pa.timestamp("us", tz="UTC")
                    elif name == "target_date":
                        dtype = pa.date32()
                    fields.append(
                        pa.field(
                            name,
                            dtype,
                            nullable=name in {"header_version", "requested_at", "received_at"},
                        )
                    )
                table = pa.Table.from_pylist([row.model_dump()], schema=pa.schema(fields))
                path = self.root / "shards" / (digest + ".parquet")
                path.parent.mkdir(exist_ok=True)
                temp = path.with_suffix(".tmp")
                pq.write_table(table, temp, compression="zstd")
                if not pq.read_table(temp).equals(table):
                    raise StoreError("NBM Parquet verification failed")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temp, path)
                manifest["objects"][identity] = dict(
                    file=str(path.relative_to(self.root)),
                    sha256=file_checksums(path)[2],
                    row_sha256=digest,
                    product=row.product,
                    available_at=row.available_at.isoformat(),
                )
                changed = True
            if changed:
                atomic_json(self.root / "nbm-manifest.json", manifest)
        return changed

    def _get_nbm(self, station, as_of, product):
        from kwb.schemas import NBPForecast, NBSForecast

        as_of = aware_utc(as_of)
        files = []
        for identity, entry in self._nbm_manifest()["objects"].items():
            # Legacy unqualified identities are NYC; new cities have explicit prefixes.
            station_matches = (
                identity.startswith("blend.")
                if station == "KNYC"
                else identity.startswith(station + "/")
            )
            if not station_matches:
                continue
            if entry["product"] != product or datetime.fromisoformat(entry["available_at"]) > as_of:
                continue
            path = self.root / entry["file"]
            if file_checksums(path)[2] != entry["sha256"]:
                raise StoreError("NBM shard integrity mismatch")
            files.append(str(path))
        if not files:
            return []
        rows = self._query(
            "SELECT * FROM read_parquet(?, hive_partitioning=false) "
            "WHERE station=? AND available_at<=? ORDER BY target_date,cycle_at,key,etag",
            [files, station, as_of],
        )
        model = NBPForecast if product == "NBP" else NBSForecast
        return [model.model_validate(row) for row in rows]

    def get_nbp_forecasts(self, station: str, as_of: datetime):
        return self._get_nbm(station, as_of, "NBP")

    def get_nbs_forecasts(self, station: str, as_of: datetime):
        return self._get_nbm(station, as_of, "NBS")

    def nbm_text_reader(self, station: str, as_of: datetime):
        return NBMTextReader(
            tuple(self.get_nbp_forecasts(station, as_of)),
            tuple(self.get_nbs_forecasts(station, as_of)),
            aware_utc(as_of),
        )

    def _forecast_manifest(self) -> dict:
        path = self.root / "forecast-manifest.json"
        manifest = json.loads(path.read_text()) if path.exists() else {"version": 1, "objects": {}}
        if set(manifest) != {"version", "objects"} or manifest["version"] != 1:
            raise StoreError("Invalid forecast manifest")
        for entry in manifest["objects"].values():
            relative = Path(entry["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise StoreError("Unsafe forecast shard path")
        return manifest

    def publish_forecasts(self, rows: list[NWSForecast]) -> bool:
        """Publish one complete object's rows; equivalent reruns retain all bytes."""
        from kwb.ops.download_budget import TaskDiskBudget

        budget = TaskDiskBudget.from_environment()
        if budget:
            budget.check(4_000_000)
        import pyarrow as pa
        import pyarrow.parquet as pq

        if not rows:
            raise StoreError("Cannot publish an empty forecast object")
        rows = sorted(
            [NWSForecast.model_validate(r.model_dump()) for r in rows],
            key=lambda r: (r.station, r.key, r.period_start),
        )
        if len({(r.station, r.key) for r in rows}) != 1:
            raise StoreError("Forecast shard must contain one station and object")
        if len({r.target_date for r in rows}) != len(rows):
            raise StoreError("Duplicate climate day within forecast object")
        if len({(r.lag_seconds, r.lag_report_sha256, r.object_sha256) for r in rows}) != 1:
            raise StoreError("Inconsistent forecast provenance")
        canonical = json.dumps(
            [r.model_dump(mode="json") for r in rows], sort_keys=True, separators=(",", ":")
        ).encode()
        row_sha = hashlib.sha256(canonical).hexdigest()
        identity = rows[0].station + "/" + rows[0].key
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".forecast.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._forecast_manifest()
            previous = manifest["objects"].get(identity)
            if previous:
                path = self.root / previous["file"]
                if file_checksums(path)[2] != previous["sha256"]:
                    raise StoreError("Forecast shard integrity mismatch")
                if previous["row_sha256"] != row_sha:
                    raise StoreError("Conflicting forecast object or lag provenance")
                return False
            fields = []
            for name, field in NWSForecast.model_fields.items():
                dtype = pa.string()
                if name in {"filename_time", "available_at", "period_start", "period_end"}:
                    dtype = pa.timestamp("us", tz="UTC")
                elif name == "target_date":
                    dtype = pa.date32()
                elif field.annotation is int:
                    dtype = pa.int64()
                elif field.annotation is float:
                    dtype = pa.float64()
                fields.append(pa.field(name, dtype, nullable=False))
            table = pa.Table.from_pylist([r.model_dump() for r in rows], schema=pa.schema(fields))
            path = self.root / "shards" / (row_sha + ".parquet")
            path.parent.mkdir(exist_ok=True)
            temp = path.with_name("." + uuid.uuid4().hex + ".tmp")
            try:
                pq.write_table(table, temp, compression="zstd")
                if not pq.read_table(temp).equals(table):
                    raise StoreError("Forecast Parquet verification failed")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temp, path)
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                manifest["objects"][identity] = {
                    "file": str(path.relative_to(self.root)),
                    "row_sha256": row_sha,
                    "sha256": file_checksums(path)[2],
                    "rows": len(rows),
                    "available_at": rows[0].available_at.isoformat(),
                }
                atomic_json(self.root / "forecast-manifest.json", manifest)
            finally:
                temp.unlink(missing_ok=True)
        return True

    def get_forecasts(self, station: str, as_of: datetime) -> list[NWSForecast]:
        as_of = aware_utc(as_of)
        manifest = self._forecast_manifest()
        files = [
            str(self.root / entry["file"])
            for identity, entry in sorted(manifest["objects"].items())
            if identity.split("/", 1)[0] == station
            and datetime.fromisoformat(entry["available_at"]) <= as_of
        ]
        if not files:
            return []
        rows = self._query(
            """SELECT * FROM read_parquet(?, hive_partitioning=false)
               WHERE station = ? AND available_at <= ?
               ORDER BY filename_time, key, period_start""",
            [files, station, as_of],
        )
        return [NWSForecast.model_validate(row) for row in rows]

    def _climate_rows(self) -> list[ClimateHigh]:
        path = self.root / "climate-manifest.json"
        if not path.exists():
            return []
        manifest = strict_json(path.read_bytes())
        if manifest.get("version") != 1 or set(manifest) != {"version", "sources"}:
            raise StoreError("Invalid climate manifest")
        files = []
        for entry in manifest["sources"].values():
            relative = Path(entry["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise StoreError("Unsafe climate shard path")
            shard = self.root / relative
            if file_checksums(shard)[2] != entry["sha256"]:
                raise StoreError("Climate shard integrity mismatch")
            files.append(str(shard))
        if not files:
            return []
        return [
            ClimateHigh.model_validate(r)
            for r in self._query("SELECT * FROM read_parquet(?, hive_partitioning=false)", [files])
        ]

    def publish_climate_highs(self, rows: list[ClimateHigh]) -> bool:
        """Publish one complete source envelope without replacing older products."""
        from kwb.ops.download_budget import TaskDiskBudget

        budget = TaskDiskBudget.from_environment()
        if budget:
            budget.check(4_000_000)
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = [ClimateHigh.model_validate(r.model_dump()) for r in rows]
        if not rows or len({r.source_id for r in rows}) != 1:
            raise StoreError("Expected one nonempty climate source")
        if len({r.target_date for r in rows}) != len(rows):
            raise StoreError("Duplicate climate day")
        rows.sort(key=lambda r: r.target_date)
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".climate.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = self._climate_rows()
            validate_climate_revision_types(old + rows)
            highs = {(r.station, r.target_date, r.product_id): r.high_f for r in old}
            for row in rows:
                identity = (row.station, row.target_date, row.product_id)
                if identity in highs and highs[identity] != row.high_f:
                    raise StoreError("Conflicting high for same product")
            manifest_path = self.root / "climate-manifest.json"
            manifest = (
                strict_json(manifest_path.read_bytes())
                if manifest_path.exists()
                else {"version": 1, "sources": {}}
            )
            payload = json.dumps([r.model_dump(mode="json") for r in rows], sort_keys=True).encode()
            digest = hashlib.sha256(payload).hexdigest()
            previous = manifest["sources"].get(rows[0].source_id)
            if previous:
                if previous["row_sha256"] != digest:
                    raise StoreError("Conflicting climate source")
                return False
            fields = []
            for name in ClimateHigh.model_fields:
                dtype = pa.string()
                if name.endswith("_at"):
                    dtype = pa.timestamp("us", tz="UTC")
                elif name == "target_date":
                    dtype = pa.date32()
                elif name == "high_f":
                    dtype = pa.int64()
                elif name == "is_final":
                    dtype = pa.bool_()
                fields.append(pa.field(name, dtype, nullable=name == "high_f"))
            table = pa.Table.from_pylist([r.model_dump() for r in rows], schema=pa.schema(fields))
            shard = self.root / "shards" / (digest + ".parquet")
            shard.parent.mkdir(exist_ok=True)
            temp = shard.with_suffix(".tmp")
            try:
                pq.write_table(table, temp, compression="zstd")
                if not pq.read_table(temp).equals(table):
                    raise StoreError("Climate Parquet verification failed")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temp, shard)
                directory_fd = os.open(shard.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                manifest["sources"][rows[0].source_id] = {
                    "file": str(shard.relative_to(self.root)),
                    "sha256": file_checksums(shard)[2],
                    "row_sha256": digest,
                }
                atomic_json(manifest_path, manifest)
            finally:
                temp.unlink(missing_ok=True)
        return True

    def get_climate_issuances(self, station: str, as_of: datetime) -> list[ClimateHigh]:
        as_of = aware_utc(as_of)
        return [r for r in self._climate_rows() if r.station == station and r.available_at <= as_of]

    def get_climate_highs(self, station: str, as_of: datetime) -> list[ClimateHigh]:
        """Return the latest visible product per day, retaining nonfinal/M rows."""
        as_of = aware_utc(as_of)
        latest = {}
        for row in self._climate_rows():
            if row.station != station or row.available_at > as_of:
                continue
            previous = latest.get(row.target_date)
            if previous is None or climate_product_order(row) > climate_product_order(previous):
                latest[row.target_date] = row
        return [latest[d] for d in sorted(latest)]

    def forecast_reader(self, station: str, as_of: datetime):
        """Pin visible forecasts once; every cached read reapplies its own cutoff."""
        as_of = aware_utc(as_of)
        return ForecastReader(tuple(self.get_forecasts(station, as_of)), as_of)

    def climate_reader(self, station: str, as_of: datetime):
        """Pin all visible revisions, not just the latest at the cache horizon."""
        as_of = aware_utc(as_of)
        rows = tuple(r for r in self.get_climate_issuances(station, as_of))
        return ClimateReader(rows, as_of)

    def _observation_manifest(self) -> dict:
        path = self.root / "observation-manifest.json"
        manifest = (
            strict_json(path.read_bytes()) if path.exists() else {"version": 1, "sources": {}}
        )
        if set(manifest) != {"version", "sources"} or manifest["version"] != 1:
            raise StoreError("Invalid observation manifest")
        return manifest

    def _observation_rows(self, station: str, as_of: datetime) -> list[Observation]:
        """All visible reports, unoriginal ones included; one row per valid time."""
        files = []
        for entry in self._observation_manifest()["sources"].values():
            relative = Path(entry["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise StoreError("Unsafe observation shard path")
            if entry["station"] != station:
                continue
            if file_checksums(self.root / relative)[2] != entry["sha256"]:
                raise StoreError("Observation shard integrity mismatch")
            files.append(str(self.root / relative))
        if not files:
            return []
        rows = self._query(
            "SELECT * FROM read_parquet(?, hive_partitioning=false) "
            "WHERE station = ? AND available_at <= ? "
            "QUALIFY row_number() OVER (PARTITION BY valid_at ORDER BY source_id) = 1 "
            "ORDER BY valid_at",
            [files, station, as_of],
        )
        return [Observation.model_validate(r) for r in rows]

    def publish_observations(self, rows: list[Observation]) -> bool:
        """Publish one response's reports; overlapping reports must agree exactly."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = sorted(
            (Observation.model_validate(r.model_dump()) for r in rows), key=lambda r: r.valid_at
        )
        if not rows or len({(r.source_id, r.station) for r in rows}) != 1:
            raise StoreError("Expected one nonempty single-station observation source")
        if len({r.valid_at for r in rows}) != len(rows):
            raise StoreError("Duplicate observation time")
        station, source_id = rows[0].station, rows[0].source_id
        payload = json.dumps([r.model_dump(mode="json") for r in rows], sort_keys=True).encode()
        digest = hashlib.sha256(payload).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".observations.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._observation_manifest()
            if source_id in manifest["sources"]:
                if manifest["sources"][source_id]["row_sha256"] != digest:
                    raise StoreError("Conflicting observation source")
                return False
            horizon = datetime.max.replace(tzinfo=UTC)
            stored = {r.valid_at: r.metar for r in self._observation_rows(station, horizon)}
            if any(stored.get(r.valid_at, r.metar) != r.metar for r in rows):
                raise StoreError("Overlapping observation responses disagree")
            fields = []
            for name in Observation.model_fields:
                dtype = pa.string()
                if name.endswith("_at"):
                    dtype = pa.timestamp("us", tz="UTC")
                elif name == "temperature_tenths_c":
                    dtype = pa.int64()
                elif name == "is_original":
                    dtype = pa.bool_()
                fields.append(pa.field(name, dtype, nullable=name == "temperature_tenths_c"))
            table = pa.Table.from_pylist([r.model_dump() for r in rows], schema=pa.schema(fields))
            shard = self.root / "observations" / (digest + ".parquet")
            shard.parent.mkdir(exist_ok=True)
            temp = shard.with_suffix(".tmp")
            try:
                pq.write_table(table, temp, compression="zstd")
                if not pq.read_table(temp).equals(table):
                    raise StoreError("Observation Parquet verification failed")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temp, shard)
            finally:
                temp.unlink(missing_ok=True)
            manifest["sources"][source_id] = {
                "file": str(shard.relative_to(self.root)),
                "sha256": file_checksums(shard)[2],
                "row_sha256": digest,
                "station": station,
            }
            atomic_json(self.root / "observation-manifest.json", manifest)
        return True

    def get_observations(self, station: str, as_of: datetime) -> list[Observation]:
        """Return visible original reports; the others have no known arrival time."""
        rows = self._observation_rows(station, aware_utc(as_of))
        return [r for r in rows if r.is_original]

    def observation_reader(self, station: str, as_of: datetime):
        """Pin visible reports once; every read reapplies its own cutoff."""
        as_of = aware_utc(as_of)
        return ObservationReader(station, tuple(self.get_observations(station, as_of)), as_of)

    def _nbh_manifest(self) -> dict:
        path = self.root / "nbh-manifest.json"
        manifest = strict_json(path.read_bytes()) if path.exists() else {"version": 1, "shards": {}}
        if set(manifest) != {"version", "shards"} or manifest["version"] != 1:
            raise StoreError("Invalid NBH manifest")
        return manifest

    def publish_nbh(self, rows: list[NBHForecast]) -> bool:
        """Publish cards in one immutable shard; a cycle and station are stored once."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = sorted(
            (NBHForecast.model_validate(r.model_dump()) for r in rows),
            key=lambda r: (r.station, r.cycle_at),
        )
        identities = [f"{r.station}/{r.cycle_at.isoformat()}" for r in rows]
        if not rows or len(set(identities)) != len(rows):
            raise StoreError("Expected nonempty NBH rows with one card per station and cycle")
        payload = json.dumps([r.model_dump(mode="json") for r in rows], sort_keys=True).encode()
        digest = hashlib.sha256(payload).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".nbh.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._nbh_manifest()
            if digest in manifest["shards"]:
                return False
            stored = {i for shard in manifest["shards"].values() for i in shard["identities"]}
            if stored & set(identities):
                raise StoreError("Conflicting NBH card for a stored station and cycle")
            fields = []
            for name in NBHForecast.model_fields:
                dtype = pa.string()
                if name.endswith("_at") or name == "last_modified":
                    dtype = pa.timestamp("us", tz="UTC")
                elif name.endswith("_f"):
                    dtype = pa.list_(pa.int64())
                fields.append(pa.field(name, dtype, nullable=False))
            table = pa.Table.from_pylist([r.model_dump() for r in rows], schema=pa.schema(fields))
            shard = self.root / "nbh" / (digest + ".parquet")
            shard.parent.mkdir(exist_ok=True)
            temp = shard.with_suffix(".tmp")
            try:
                pq.write_table(table, temp, compression="zstd")
                if pq.read_table(temp).to_pylist() != table.to_pylist():
                    raise StoreError("NBH Parquet verification failed")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temp, shard)
            finally:
                temp.unlink(missing_ok=True)
            manifest["shards"][digest] = {
                "file": str(shard.relative_to(self.root)),
                "sha256": file_checksums(shard)[2],
                "identities": identities,
            }
            atomic_json(self.root / "nbh-manifest.json", manifest)
        return True

    def get_nbh(self, station: str, as_of: datetime) -> list[NBHForecast]:
        """Return visible hourly cards in cycle order."""
        as_of = aware_utc(as_of)
        files = []
        for entry in self._nbh_manifest()["shards"].values():
            relative = Path(entry["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise StoreError("Unsafe NBH shard path")
            if file_checksums(self.root / relative)[2] != entry["sha256"]:
                raise StoreError("NBH shard integrity mismatch")
            files.append(str(self.root / relative))
        if not files:
            return []
        rows = self._query(
            "SELECT * FROM read_parquet(?, hive_partitioning=false) "
            "WHERE station = ? AND available_at <= ? ORDER BY cycle_at",
            [files, station, as_of],
        )
        return [
            NBHForecast.model_validate(
                {
                    **r,
                    "temperature_f": tuple(r["temperature_f"]),
                    "spread_f": tuple(r["spread_f"]),
                }
            )
            for r in rows
        ]

    def nbh_reader(self, station: str, as_of: datetime):
        """Pin visible cards once; every read reapplies its own cutoff."""
        as_of = aware_utc(as_of)
        return NBHReader(station, tuple(self.get_nbh(station, as_of)), as_of)

    def get_observed_target_dates(self, series: str, as_of: datetime) -> list:
        """Inventory quoted dates without exposing future observations."""
        as_of = aware_utc(as_of)
        files = self._files(self._manifest(), "market_snapshots", as_of)
        if not files:
            return []
        rows = self._query(
            "SELECT DISTINCT target_date FROM read_parquet(?, hive_partitioning=false) "
            "WHERE series_ticker = ? AND available_at <= ? ORDER BY target_date",
            [files, series, as_of],
        )
        return [r["target_date"] for r in rows]

    def get_frozen_predictions(self, station: str, as_of: datetime) -> list[dict]:
        """Read checksum-pinned counterfactual predictions, never refitting a model."""
        as_of = aware_utc(as_of)
        manifest = strict_json((self.root / "frozen-manifest.json").read_bytes())
        path = self.root / "predictions.json"
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != manifest["files"]["predictions.json"]:
            raise StoreError("Frozen predictions integrity mismatch")
        document = json.loads(payload)
        if document["config_commit"] != manifest["config_commit"]:
            raise StoreError("Frozen config commit mismatch")
        rows = []
        seen = set()
        for row in document["predictions"]:
            if row["config_commit"] != manifest["config_commit"]:
                raise StoreError("Frozen row config commit mismatch")
            if (row["station"], row["day"]) in seen:
                raise StoreError("Duplicate frozen prediction date")
            seen.add((row["station"], row["day"]))
            cutoff = aware_utc(datetime.fromisoformat(row["as_of"]))
            if row["station"] == station and cutoff <= as_of:
                rows.append(row)
        return sorted(rows, key=lambda r: r["day"])

    def get_market_snapshots(self, series: str, as_of: datetime) -> list[MarketSnapshot]:
        as_of = aware_utc(as_of)
        files = self._files(self._manifest(), "market_snapshots", as_of)
        if not files:
            return []
        rows = self._query(
            """
            WITH visible AS (
                SELECT * FROM read_parquet(?, hive_partitioning=false)
                WHERE series_ticker = ? AND available_at <= ?
            )
            , latest AS (
                SELECT * FROM visible
                QUALIFY row_number() OVER (
                    PARTITION BY ticker ORDER BY available_at DESC, source_id DESC
                ) = 1
            )
            SELECT * FROM latest WHERE close_time > ? ORDER BY ticker
        """,
            [files, series, as_of, as_of],
        )
        return [MarketSnapshot.model_validate(row) for row in rows]

    def get_settlements(self, series: str, as_of: datetime) -> list[Settlement]:
        as_of = aware_utc(as_of)
        files = self._files(self._manifest(), "settlements", as_of)
        if not files:
            return []
        rows = self._query(
            """
            SELECT * FROM read_parquet(?, hive_partitioning=false)
            WHERE series_ticker = ? AND available_at <= ?
            QUALIFY row_number() OVER (
                PARTITION BY ticker ORDER BY available_at DESC, source_id DESC
            ) = 1 ORDER BY ticker
            """,
            [files, series, as_of],
        )
        return [Settlement.model_validate(row) for row in rows]

    def get_market_history(
        self, series: str, start: datetime, as_of: datetime
    ) -> list[MarketSnapshot]:
        start, as_of = aware_utc(start), aware_utc(as_of)
        if start > as_of:
            raise StoreError("History start must not be after as_of")
        files = self._files(self._manifest(), "market_snapshots", as_of)
        if not files:
            return []
        rows = self._query(
            """
            SELECT * FROM read_parquet(?, hive_partitioning=false)
            WHERE series_ticker = ? AND available_at >= ? AND available_at <= ?
            ORDER BY available_at, ticker, source_id
        """,
            [files, series, start, as_of],
        )
        return [MarketSnapshot.model_validate(row) for row in rows]

    def get_orderbook(self, ticker: str, as_of: datetime) -> OrderBookSnapshot | None:
        as_of = aware_utc(as_of)
        manifest = self._manifest()  # Pin the same generation for the header and levels.
        files = self._files(manifest, "orderbook_snapshots", as_of)
        if not files:
            return None
        headers = self._query(
            """
            SELECT * FROM read_parquet(?, hive_partitioning=false)
            WHERE ticker = ? AND available_at <= ?
            ORDER BY available_at DESC, source_id DESC LIMIT 1
        """,
            [files, ticker, as_of],
        )
        if not headers:
            return None
        header = OrderBookHeader.model_validate(headers[0])
        rows = self._query(
            """
            SELECT * FROM read_parquet(?, hive_partitioning=false)
            WHERE ticker = ? AND source_id = ? AND available_at = ? AND available_at <= ?
            ORDER BY side, level_index
        """,
            [
                self._files(manifest, "orderbook_levels", as_of),
                ticker,
                header.source_id,
                header.available_at,
                as_of,
            ],
        )
        levels = [OrderBookLevel.model_validate(row) for row in rows]
        if (sum(row.side == "yes" for row in levels), sum(row.side == "no" for row in levels)) != (
            header.yes_level_count,
            header.no_level_count,
        ):
            raise StoreError(f"{header.source_id}: book header and levels disagree")
        return OrderBookSnapshot(header=header, levels=levels)

    def publish_hour(
        self, hour: str, rows: dict[str, list[Provenance]], sources: dict[str, str]
    ) -> None:
        """Merge reruns/supplements by source identity, then atomically publish all tables."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".write.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = self._manifest()
            previous = manifest["hours"].get(hour)
            previous_sources = (
                json.loads((self.root / previous["sources_file"]).read_text()) if previous else {}
            )
            combined_sources = dict(previous_sources)
            for source, digest in sources.items():
                if source in combined_sources and combined_sources[source] != digest:
                    raise StoreError(f"{source}: conflicting envelope on rerun")
                combined_sources[source] = digest
            tables = {}
            for name, model in TABLE_MODELS.items():
                existing = (
                    []
                    if not previous or name not in previous["files"]
                    else pq.ParquetFile(self.root / previous["files"][name]).read().to_pylist()
                )
                # Recompute supplied sources, retaining older supplements not supplied this run.
                existing = [record for record in existing if record["source_id"] not in sources]
                merged = {}
                observations = {}
                for record in existing + [row.model_dump() for row in rows.get(name, [])]:
                    record = model.model_validate(record).model_dump()
                    if (
                        record["available_at"].strftime("%Y-%m-%dT%H") != hour
                        or record["available_date"] != record["available_at"].date()
                    ):
                        raise StoreError(f"{record['source_id']}: wrong availability partition")
                    if combined_sources.get(record["source_id"]) != record["source_sha256"]:
                        raise StoreError(f"{record['source_id']}: row has no matching envelope")
                    identity = (
                        record["source_id"],
                        record["ticker"],
                        record.get("side"),
                        record.get("level_index"),
                    )
                    if identity in merged and merged[identity] != record:
                        raise StoreError(f"{record['source_id']}: conflicting duplicate row")
                    observed = (
                        record["ticker"],
                        record["available_at"],
                        record.get("side"),
                        record.get("level_index"),
                    )
                    content = {k: v for k, v in record.items() if k not in Provenance.model_fields}
                    if observed in observations and observations[observed] != content:
                        raise StoreError(
                            f"{record['source_id']}: conflicting simultaneous observations"
                        )
                    observations[observed] = content
                    merged[identity] = record
                sort = (
                    (
                        lambda row: (
                            row["series_ticker"],
                            row["ticker"],
                            row["available_at"],
                            row["source_id"],
                        )
                    )
                    if name in {"market_snapshots", "settlements"}
                    else (
                        lambda row: (
                            row["ticker"],
                            row["available_at"],
                            row["source_id"],
                            row.get("side", ""),
                            row.get("level_index", 0),
                        )
                    )
                )
                tables[name] = pa.Table.from_pylist(
                    sorted(merged.values(), key=sort), schema=arrow_schema(model)
                )
            if previous and combined_sources == previous_sources:
                # Rows were still checked above: source hashes alone never mask a parser change.
                unchanged = set(previous["files"]) == set(TABLE_MODELS) and all(
                    tables[name].equals(pq.ParquetFile(self.root / previous["files"][name]).read())
                    for name in TABLE_MODELS
                )
                if unchanged:
                    return
            files = {}
            generation = uuid.uuid4().hex
            source_file = Path("generations") / generation / "sources.json"
            atomic_json(self.root / source_file, combined_sources)
            for name, table in tables.items():
                relative = (
                    Path("generations")
                    / generation
                    / name
                    / f"available_date={hour[:10]}"
                    / f"{hour}.parquet"
                )
                path = self.root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(
                    table,
                    path,
                    compression="zstd",
                    compression_level=3,
                    row_group_size=131072,
                    version="2.6",
                )
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                if not pq.ParquetFile(path).read().equals(table):
                    raise StoreError(f"{path}: Parquet verification failed")
                directory = path.parent
                while directory != self.root:
                    fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    directory = directory.parent
                files[name] = str(relative)
            manifest["hours"][hour] = {
                "sources_file": str(source_file),
                "files": files,
                "tables_version": 2,
            }
            atomic_json(self.root / "manifest.json", manifest)


class ForecastReader:
    def __init__(self, rows, horizon):
        self._rows, self.horizon = rows, horizon

    def get_forecasts(self, station: str, as_of: datetime) -> list[NWSForecast]:
        as_of = aware_utc(as_of)
        if as_of > self.horizon:
            raise StoreError("Query exceeds pinned forecast horizon")
        return [r for r in self._rows if r.station == station and r.available_at <= as_of]


class ObservationReader:
    """Pinned visible reports for one station; bisection replaces repeated queries."""

    def __init__(self, station, rows, horizon):
        self.station, self.rows, self.horizon = station, rows, horizon
        self.times = [r.available_at for r in rows]

    def get_observations(self, station: str, as_of: datetime) -> list[Observation]:
        as_of = aware_utc(as_of)
        if station != self.station or as_of > self.horizon:
            raise StoreError("Query is outside the pinned observations")
        return list(self.rows[: bisect_right(self.times, as_of)])


class NBHReader:
    """Pinned visible hourly cards for one station."""

    def __init__(self, station, rows, horizon):
        self.station, self.rows, self.horizon = station, rows, horizon
        self.cycles = [r.cycle_at for r in rows]

    def latest_nbh(self, station: str, as_of: datetime) -> NBHForecast | None:
        """Newest visible cycle. Late uploads make upload order differ from cycle order."""
        as_of = aware_utc(as_of)
        if station != self.station or as_of > self.horizon:
            raise StoreError("Query is outside the pinned NBH cards")
        for index in range(bisect_right(self.cycles, as_of) - 1, -1, -1):
            if self.rows[index].available_at <= as_of:
                return self.rows[index]
        return None


class ClimateReader:
    def __init__(self, rows, horizon):
        self._rows, self.horizon = rows, horizon

    def get_climate_highs(self, station: str, as_of: datetime) -> list[ClimateHigh]:
        as_of = aware_utc(as_of)
        if as_of > self.horizon:
            raise StoreError("Query exceeds pinned climate horizon")
        latest = {}
        for row in self._rows:
            if row.station != station or row.available_at > as_of:
                continue
            previous = latest.get(row.target_date)
            if previous is None or climate_product_order(row) > climate_product_order(previous):
                latest[row.target_date] = row
        return [latest[d] for d in sorted(latest)]


class NBMTextReader:
    def __init__(self, nbp, nbs, horizon):
        self.nbp, self.nbs, self.horizon = nbp, nbs, horizon

    def _get(self, rows, station, as_of):
        as_of = aware_utc(as_of)
        if as_of > self.horizon:
            raise StoreError("Query exceeds pinned NBM horizon")
        return [r for r in rows if r.station == station and r.available_at <= as_of]

    def get_nbp_forecasts(self, station: str, as_of: datetime):
        return self._get(self.nbp, station, as_of)

    def get_nbs_forecasts(self, station: str, as_of: datetime):
        return self._get(self.nbs, station, as_of)


class LiveHistoryStore:
    """Load immutable seed/deltas here; existing readers enforce every as-of query."""

    def __init__(self, root=None, *, batches=()):
        from kwb.schemas import LiveHistoryBatch

        self.root = Path(root) if root is not None else None
        loaded = []
        if self.root is not None:
            paths = [self.root / "history/seed.json.gz"]
            paths.extend(sorted((self.root / "history/days").glob("*.json.gz")))
            for path in paths:
                loaded.append(
                    LiveHistoryBatch.model_validate_json(gzip.decompress(path.read_bytes()))
                )
        loaded.extend(batches)
        self.batches = tuple(loaded)
        horizon = datetime.max.replace(tzinfo=UTC)
        self.forecasts = ForecastReader(tuple(r for b in loaded for r in b.forecasts), horizon)
        self.nbm = NBMTextReader(
            tuple(r for b in loaded for r in b.nbp),
            tuple(r for b in loaded for r in b.nbs),
            horizon,
        )
        climate = {}
        self.warnings = []
        for batch in loaded:
            for row in batch.climate:
                identity = row.station, row.target_date, row.product_id
                previous = climate.get(identity)
                if previous is not None and (
                    previous.high_f,
                    previous.is_final,
                    previous.available_at,
                ) != (row.high_f, row.is_final, row.available_at):
                    self.warnings.append(
                        dict(
                            kind="cli_product_changed",
                            station=row.station,
                            day=str(row.target_date),
                            product_id=row.product_id,
                            first=previous.model_dump(mode="json"),
                            observed=row.model_dump(mode="json"),
                        )
                    )
                climate.setdefault(identity, row)
        self.climate_rows = tuple(climate.values())
        self.climate = ClimateReader(self.climate_rows, horizon)

    def get_forecasts(self, station, as_of):
        return self.forecasts.get_forecasts(station, as_of)

    def get_nbp_forecasts(self, station, as_of):
        return self.nbm.get_nbp_forecasts(station, as_of)

    def get_nbs_forecasts(self, station, as_of):
        return self.nbm.get_nbs_forecasts(station, as_of)

    def get_climate_highs(self, station, as_of):
        return self.climate.get_climate_highs(station, as_of)

    def get_climate_issuances(self, station, as_of):
        as_of = aware_utc(as_of)
        return [r for r in self.climate_rows if r.station == station and r.available_at <= as_of]

    def get_live_forecasts(self):
        from kwb.schemas import LiveForecast

        return [
            LiveForecast.model_validate_json(p.read_bytes())
            for p in sorted((self.root / "forecasts").glob("*.json"))
        ]

    def get_log_records(self, directory):
        if directory not in {
            "receipts",
            "scores",
            "missing",
            "missed",
            "labels",
            "start",
            "warnings",
        }:
            raise ValueError("Unknown log record directory")
        return [json.loads(p.read_bytes()) for p in sorted((self.root / directory).glob("*.json"))]

    def get_fit_training_reference(self, quarter):
        """Return the canonical snapshot, or the history at a legacy fit's first commit."""
        import subprocess

        snapshot = self.root / "fits" / f"{quarter}-rows.json.gz"
        if snapshot.exists():
            payload = gzip.decompress(snapshot.read_bytes())
            strict_json(payload)
            return json.loads(payload), None
        # Existing Q4 weights predate snapshots. Read their introducing tree, never
        # today's mutable view; forecast-log's immutable seed is present in that tree.
        commits = subprocess.check_output(
            [
                "git",
                "-C",
                str(self.root),
                "log",
                "--diff-filter=A",
                "--format=%H",
                "--",
                f"fits/{quarter}.json",
            ],
            text=True,
        ).splitlines()
        if not commits:
            raise StoreError("Missing committed fit history")
        commit = commits[-1]
        names = subprocess.check_output(
            [
                "git",
                "-C",
                str(self.root),
                "ls-tree",
                "-r",
                "--name-only",
                commit,
                "--",
                "history/seed.json.gz",
                "history/days",
            ],
            text=True,
        ).splitlines()
        from kwb.schemas import LiveHistoryBatch

        batches = []
        for name in sorted(names, key=lambda name: (name != "history/seed.json.gz", name)):
            if not name.endswith(".json.gz"):
                raise StoreError("Unexpected history file in fit tree")
            payload = subprocess.check_output(
                ["git", "-C", str(self.root), "show", f"{commit}:{name}"]
            )
            batches.append(LiveHistoryBatch.model_validate_json(gzip.decompress(payload)))
        return None, LiveHistoryStore(batches=batches)
