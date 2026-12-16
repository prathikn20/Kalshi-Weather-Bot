"""Boundary and invariant tests for lossless NBM card acquisition."""

import base64
import hashlib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from kwb.collectors.nbm_text import NBMTextCollector
from kwb.ops.nbm_text_backfill import choose_day, enforce_stops, summarize
from kwb.parse.nbm_text import MissingInput, cell, isolate_card, parse_card
from kwb.schemas import NBMTextRaw
from kwb.store import Store

FIXTURES = Path(__file__).parent / "fixtures/nbm_text"


def raw(name="20230215-nbp"):
    return NBMTextRaw.model_validate_json((FIXTURES / (name + ".json")).read_bytes())


def changed_body(record, body):
    return record.model_copy(
        update=dict(
            body_base64=base64.b64encode(body).decode(),
            source_sha256=hashlib.sha256(body).hexdigest(),
            range_end=record.range_start + len(body) - 1,
        )
    )


@pytest.mark.parametrize(
    "name", ["20230215-nbp", "20230215-nbs", "versionless-nbp", "versionless-nbs"]
)
def test_nbm_forecasts_become_visible_exactly_five_minutes_after_s3_last_modified(tmp_path, name):
    record = versionless(name[-3:].upper()) if name.startswith("versionless") else raw(name)
    row = parse_card(record, record.object.cycle_at.date() + timedelta(days=1))
    assert row.available_at == row.last_modified + timedelta(minutes=5)
    assert row.received_at != row.available_at
    assert row.availability_basis == "s3_last_modified_plus_5m"
    store = Store(tmp_path)
    assert store.publish_nbm_text([row])
    reader = store.nbm_text_reader("KNYC", row.available_at + timedelta(days=1))
    for microseconds, count in ((-1, 0), (0, 1), (1, 1)):
        cutoff = row.available_at + timedelta(microseconds=microseconds)
        expected = [row] if count else []
        accessor = "get_" + record.object.product.lower() + "_forecasts"
        assert getattr(store, accessor)("KNYC", cutoff) == expected
        assert getattr(reader, accessor)("KNYC", cutoff) == expected


def test_nbm_maximum_columns_are_selected_by_valid_time_and_never_as_minimum_columns():
    for name, high, version in (
        ("20200929-nbp", 69, "4.0"),
        ("20230215-nbp", 64, "4.1"),
        ("20260915-nbp", 79, "5.0"),
        ("20230215-nbs", 64, "4.1"),
        ("20260915-nbs", 80, "5.0"),
    ):
        record = raw(name)
        target = record.object.cycle_at.date() + timedelta(days=1)
        row = parse_card(record, target)
        assert getattr(row, "txnmn", getattr(row, "txn", None)) == high
        assert row.high_valid_at == datetime.combine(
            target + timedelta(days=1), datetime.min.time(), UTC
        )
        assert row.header_version == version
    record = raw()
    assert b"TXNMN  54| 64" in base64.b64decode(record.body_base64)


def test_fixed_width_nbm_cells_preserve_adjacent_negative_blank_and_missing_values():
    line = b"100-12  0"
    assert [cell(line, i) for i in (0, 3, 6)] == [100, -12, 0]
    for value in (b"   ", b"-99", b"999"):
        with pytest.raises(MissingInput):
            cell(value, 0)
    for value in (b" 1", b"1.0", b"---"):
        with pytest.raises(ValueError):
            cell(value, 0)


@pytest.mark.parametrize("fault", ["truncated", "duplicate", "station", "date", "cycle", "product"])
def test_incomplete_duplicate_wrong_station_and_key_mismatched_cards_raise(fault):
    record = raw()
    body = base64.b64decode(record.body_base64)
    if fault == "truncated":
        body = body[:700]
    elif fault == "duplicate":
        body = body + body
    elif fault == "station":
        body = body.replace(b" KNYC ", b" KXXX ")
    elif fault == "date":
        body = body.replace(b"2/15/2023", b"2/14/2023")
    elif fault == "cycle":
        body = body.replace(b"1300 UTC", b"0700 UTC")
    else:
        body = body.replace(b"NBP GUIDANCE", b"NBS GUIDANCE")
    with pytest.raises(ValueError):
        parse_card(changed_body(record, body), date(2023, 2, 16))


def test_range_extraction_matches_the_exact_card_bytes_in_six_saved_full_files():
    # CI fixtures are exact slices; local independent full-file audit is also required.
    for path in sorted(FIXTURES.glob("*.json")):
        record = NBMTextRaw.model_validate_json(path.read_bytes())
        body = base64.b64decode(record.body_base64)
        card, start, end = isolate_card(body)
        row = parse_card(record, record.object.cycle_at.date() + timedelta(days=1))
        assert start == 400
        assert row.card_sha256 == hashlib.sha256(card).hexdigest()
        assert row.card_start == record.range_start + start
        assert row.card_end == record.range_start + end - 1
        assert card.endswith(b"\n")
    assert len(list(FIXTURES.glob("*.json"))) == 6


def test_every_product_and_target_has_a_usable_row_or_an_explicit_ledger_reason(tmp_path):
    record = raw()
    day = date(2023, 2, 16)
    late = record.object.model_copy(update={"last_modified": datetime(2023, 2, 15, 18, tzinfo=UTC)})

    class Collector:
        def object_info(self, product, cycle):
            return late if cycle.hour == 13 else None

    result = choose_day(Collector(), Store(tmp_path), "NBP", day)
    assert result == dict(
        day=str(day),
        product="NBP",
        usable=False,
        ledger=[
            dict(cycle="2023-02-15T13:00:00+00:00", reason="upload unavailable at decision"),
            dict(cycle="2023-02-15T07:00:00+00:00", reason="object absent"),
        ],
    )
    result["product"] = "NBS"
    rows = [result, dict(result, product="NBP")]
    summary = summarize(rows)
    assert summary["missing_union"] == 1
    assert summary["missing_by_product"] == {"NBP": 1, "NBS": 1}
    enforce_stops(dict(summary, missing_union=41))
    with pytest.raises(RuntimeError):
        enforce_stops(dict(summary, missing_union=42))
    with pytest.raises(RuntimeError):
        enforce_stops(dict(summary, isolation_files=11))


def test_rerunning_nbm_backfill_repeats_no_completed_download_and_preserves_identical_rows(
    tmp_path,
):
    record = raw()
    row = parse_card(record, date(2023, 2, 16))
    store = Store(tmp_path / "store")
    assert store.publish_nbm_text([row])
    assert not store.publish_nbm_text([row])
    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state")
    # Simulate successful extraction and completion, then forbid all network calls.
    identity = hashlib.sha256((record.object.key + record.object.etag).encode()).hexdigest()
    path = collector.state_root / "cards" / (identity + ".json")
    path.parent.mkdir()
    path.write_text(record.model_dump_json())
    collector.read_range = lambda *args: pytest.fail("completed card was downloaded again")
    assert collector.fetch_card(record.object) == record
    assert store.get_nbp_forecasts("KNYC", row.available_at) == [row]


def test_whole_file_ranges_and_budget_overruns_are_refused_before_network_calls(tmp_path):
    collector = NBMTextCollector(
        tmp_path / "raw",
        tmp_path / "state",
        byte_cap=100,
        open_url=lambda *a, **k: pytest.fail("network request exceeded the byte budget"),
    )
    with pytest.raises(ValueError):
        collector.read_range(raw().object, 0, raw().object.object_size - 1)
    with pytest.raises(RuntimeError, match="cap"):
        collector.request("https://example.invalid", limit=100)
    assert collector.counts()["requests"] == 0


def test_s3_range_reads_use_if_match_and_reject_inconsistent_response_metadata(tmp_path):
    from email.utils import format_datetime

    from kwb.collectors.nbm_text import ObjectChanged

    record = raw()
    body = base64.b64decode(record.body_base64)
    requests = []

    class Response:
        status = 206
        headers = {
            "ETag": record.object.etag,
            "Last-Modified": format_datetime(record.object.last_modified, usegmt=True),
            "Content-Range": (
                f"bytes {record.range_start}-{record.range_end}/{record.object.object_size}"
            ),
        }

        def read(self, limit):
            return body[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def open_url(request, timeout):
        requests.append(request)
        return Response()

    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state", open_url=open_url)
    loaded = collector.read_range(record.object, record.range_start, record.range_end)
    assert loaded.body_base64 == record.body_base64
    assert requests[0].get_header("If-match") == record.object.etag
    assert requests[0].get_header("Range") == f"bytes={record.range_start}-{record.range_end}"
    bad = record.object.model_copy(
        update={"last_modified": record.object.last_modified + timedelta(seconds=1)}
    )
    with pytest.raises(ObjectChanged):
        collector.read_range(bad, record.range_start, record.range_end)
    assert len(requests) == 1


def test_completed_raw_responses_are_reconciled_after_a_crash_without_another_get(tmp_path):
    class Response:
        status, headers = 200, {}

        def read(self, limit):
            return b"raw bytes"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    collector = NBMTextCollector(
        tmp_path / "raw", tmp_path / "state", open_url=lambda *a, **k: Response()
    )
    expected = collector.request("https://example.invalid", limit=20)
    collector.db.execute("UPDATE attempts SET path=NULL,bytes=NULL,status=NULL")
    collector.db.close()
    collector = NBMTextCollector(
        tmp_path / "raw",
        tmp_path / "state",
        open_url=lambda *a, **k: pytest.fail("repeated completed GET"),
    )
    assert collector.request("https://example.invalid", limit=20) == expected


def test_s3_slow_down_responses_are_archived_and_backed_off_before_retry(tmp_path):
    sleeps, attempts = [], []

    class Response:
        headers = {}

        def __init__(self, status):
            self.status = status

        def read(self, limit):
            return b"slow" if self.status == 503 else b"okay"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def open_url(*a, **k):
        attempts.append(1)
        return Response(503 if len(attempts) == 1 else 200)

    collector = NBMTextCollector(
        tmp_path / "raw", tmp_path / "state", open_url=open_url, sleep=sleeps.append
    )
    assert collector.request("https://example.invalid", limit=10)["status"] == 200
    assert len(attempts) == 2 and len(sleeps) == 1 and sleeps[0] >= 1
    assert collector.counts()["requests"] == 2
    assert len(list((tmp_path / "raw").glob("*/*.json.gz"))) == 2


def test_saved_full_file_oracles_equal_all_six_live_range_fixture_cards():
    import os
    import re
    import sqlite3

    root = os.environ.get("KWB_NBM_SURVEY_ROOT")
    if root is None:
        pytest.skip("Set KWB_NBM_SURVEY_ROOT for the saved full-file oracle")
    root = Path(root)
    db = sqlite3.connect(root / "requests.sqlite")
    files = dict(
        db.execute(
            "SELECT url,file FROM requests WHERE kind='object' "
            "AND range_header IS NULL AND error IS NULL"
        )
    )
    for path in sorted(FIXTURES.glob("*.json")):
        record = NBMTextRaw.model_validate_json(path.read_bytes())
        full = (
            root / files["https://noaa-nbm-grib2-pds.s3.amazonaws.com/" + record.object.key]
        ).read_bytes()
        start = full.index(b" KNYC    NBM")
        # Independent oracle does not use the production header regex or offsets.
        following = re.search(rb"\n [A-Z0-9]{4} +NBM V", full[start + 1 :])
        end = start + 1 + following.start() + 1
        card, _, _ = isolate_card(base64.b64decode(record.body_base64))
        assert full[start:end] == card
        assert full[record.range_start : record.range_end + 1] == base64.b64decode(
            record.body_base64
        )


def versionless(product="NBP"):
    path = FIXTURES / "versionless" / f"20261213-{product.lower()}.json"
    return NBMTextRaw.model_validate_json(path.read_bytes())


def test_real_versionless_cards_preserve_their_headers_and_all_required_temperature_values():
    nbp = parse_card(versionless(), date(2026, 12, 14))
    nbs = parse_card(versionless("NBS"), date(2026, 12, 14))
    assert (nbp.txnmn, nbp.txnsd, nbp.txnp5) == (63, 1, 63)
    assert (nbs.txn, nbs.xnd, nbs.tmp_06, nbs.tmp_09, nbs.tmp_12) == (64, 2, 50, 50, 52)
    for row in (nbp, nbs):
        assert row.header_version is None and row.header_version_missing
        assert (
            base64.b64decode(row.original_header_base64)
            == (
                f" KNYC    NBM  {row.product} GUIDANCE    12/13/2026  "
                f"{row.cycle_at.hour:02}00 UTC\n"
            ).encode()
        )


@pytest.mark.parametrize("fault", ["date", "cycle", "forecast_hours", "malformed_version"])
def test_versionless_cards_with_wrong_dates_cycles_or_forecast_hours_raise(fault):
    record = versionless()
    body = base64.b64decode(record.body_base64)
    if fault == "date":
        body = body.replace(b"12/13/2026", b"12/12/2026")
    elif fault == "cycle":
        body = body.replace(b"1300 UTC", b"1200 UTC")
    elif fault == "forecast_hours":
        body = body.replace(b"FHR    23|", b"FHR    24|")
    else:
        body = body.replace(b"NBM  NBP", b"NBM V5.bad NBP")
    with pytest.raises(ValueError):
        parse_card(changed_body(record, body), date(2026, 12, 14))


def test_search_finds_a_versionless_card_among_versionless_neighbors_within_the_cap(tmp_path):
    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state")
    record = versionless()
    reads = []

    def read_range(obj, start, end):
        reads.append((start, end))
        return record

    collector.read_range = read_range
    assert collector.fetch_card(record.object, hint_offset=record.range_start) == record
    assert len(reads) == 1 and sum(b - a + 1 for a, b in reads) <= 6_000_000


def test_reaching_the_search_cap_falls_back_to_the_next_cycle_without_reading_more(tmp_path):
    from kwb.collectors.nbm_text import SEARCH_CAP

    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state")
    record = versionless()
    later = record.object
    earlier_cycle = later.cycle_at.replace(hour=7)
    earlier = later.model_copy(
        update={"cycle_at": earlier_cycle, "key": "blend.20261213/07/text/blend_nbptx.t07z"}
    )
    body = base64.b64decode(record.body_base64).replace(b"1300 UTC", b"0700 UTC")
    lines = body.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith(b" FHR "):
            line = bytearray(line)
            for column in range(18):
                pos = 7 + 4 * column
                line[pos : pos + 3] = f"{int(line[pos : pos + 3]) + 6:3}".encode()
            lines[i] = bytes(line)
    fallback = changed_body(record, b"".join(lines)).model_copy(update={"object": earlier})
    reads = []

    def read_range(obj, start, end):
        reads.append((obj.cycle_at.hour, end - start + 1))
        if obj.cycle_at.hour == 7:
            return fallback
        return changed_body(record, b" " * (end - start + 1))

    collector.read_range = read_range
    collector.object_info = lambda product, cycle: later if cycle.hour == 13 else earlier
    result = choose_day(collector, Store(tmp_path / "store"), "NBP", date(2026, 12, 14))
    assert result["usable"] and result["cycle"] == 7
    assert len(result["ledger"]) == 1
    assert result["ledger"][0]["reason"] == "six MB per-object search cap reached"
    assert result["ledger"][0]["isolation_failure"]
    assert sum(size for hour, size in reads if hour == 13) <= SEARCH_CAP
    assert reads[-1][0] == 7


def test_real_v4_nbs_and_seven_utc_nbp_highs_are_selected_by_their_valid_times():
    for name, target, expected in (
        ("20200929-nbs16", date(2020, 9, 30), 70),
        ("20261213-nbp07", date(2026, 12, 14), 64),
    ):
        record = NBMTextRaw.model_validate_json(
            (FIXTURES / "additional" / (name + ".json")).read_bytes()
        )
        row = parse_card(record, target)
        assert getattr(row, "txnmn", getattr(row, "txn", None)) == expected
        assert row.high_valid_at == datetime.combine(
            target + timedelta(days=1), datetime.min.time(), UTC
        )
    assert row.txnmn != 49
