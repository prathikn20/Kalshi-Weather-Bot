"""Real GRIB boundaries, bounded candidate selection, and point-in-time forecasts."""

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from kwb.ops.ndfd_backfill import project, run_backfill, stored_rows
from kwb.ops.ndfd_point_check import load_stations
from kwb.parse.ndfd import ObjectInfo
from kwb.parse.ndfd_decode import decode_grib
from kwb.store import Store

FIXTURE = Path(__file__).parent / "fixtures/ndfd_points"
GRIB = FIXTURE / "conus-maxt.grib2"


def real_data(tmp_path):
    # Use the committed, unchanged single-message GRIB from PR #21.
    path = next(FIXTURE.glob("*.grib2"))
    obj = ObjectInfo("wmo/maxt/2026/11/06/YGUZ98_KWBN_202611060016", path.stat().st_size, "fixture")
    report = tmp_path / "lag.json"
    report.write_text(json.dumps({"gate_passed": True, "lag_seconds": 900}))
    station = next(s for s in load_stations() if s.station == "KNYC")
    points = tuple(decode_grib(path, obj, [station], lag=timedelta(seconds=900)))
    rows = stored_rows(
        points,
        900,
        report,
        hashlib.sha256(report.read_bytes()).hexdigest(),
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    return path, obj, report, points, rows


class Cache:
    def __init__(self, root, path):
        self.root, self.path = root, path
        self.calls = []

    def fetch_object(self, obj):
        self.calls.append(obj.key)
        return self.path


def test_every_backfilled_row_records_lag_and_exact_filename_based_availability(tmp_path):
    _, obj, _, points, rows = real_data(tmp_path)
    assert len(rows) == len(points) > 0
    for row in rows:
        assert row.available_at == obj.filename_time + timedelta(seconds=900)
        assert row.lag_seconds == 900
        assert row.lag_report_sha256
        assert row.object_sha256


@settings(max_examples=30, deadline=None)
@example(offset=0)
@example(offset=-1)
@example(offset=1)
@given(offset=st.integers(min_value=-1_000_000_000, max_value=1_000_000_000))
def test_forecast_reads_include_equality_and_never_return_future_rows(offset):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        root = Path(directory)
        _, _, _, _, rows = real_data(root)
        store = Store(root / "store")
        store.publish_forecasts(rows)
        as_of = rows[0].available_at + timedelta(microseconds=offset)
        result = store.get_forecasts("KNYC", as_of)
        assert all(r.available_at <= as_of for r in result)
        assert len(result) == (len(rows) if offset >= 0 else 0)
        assert store.get_forecasts("KLAX", as_of) == []


def test_rerunning_the_same_backfill_preserves_table_bytes(tmp_path):
    path, obj, report, points, _ = real_data(tmp_path)
    day = points[0].period.start.date() + timedelta(days=1)
    inventory = project([obj], day, day)
    store = Store(tmp_path / "store")
    cache = Cache(tmp_path, path)
    first = run_backfill(inventory, cache, store, report)
    before = {
        str(p.relative_to(store.root)): p.read_bytes() for p in store.root.rglob("*") if p.is_file()
    }
    second = run_backfill(inventory, cache, store, report)
    after = {
        str(p.relative_to(store.root)): p.read_bytes() for p in store.root.rglob("*") if p.is_file()
    }
    assert before == after
    assert first["successful_objects"] == second["successful_objects"] == 1


def test_a_corrupt_object_is_reported_in_the_coverage_ledger(tmp_path):
    path, obj, report, points, _ = real_data(tmp_path)
    corrupt = tmp_path / "corrupt.grib2"
    corrupt.write_bytes(b"corrupt GRIB bytes")
    day = points[0].period.start.date() + timedelta(days=1)
    inventory = project([obj], day, day)
    result = run_backfill(inventory, Cache(tmp_path, corrupt), Store(tmp_path / "store"), report)
    assert result["failed_objects"] == 1
    assert result["object_failures"][0]["key"] == obj.key
    assert result["object_failures"][0]["reason"]
    assert result["object_failures"][0]["evidence"]
    assert result["uncovered_days"] == 1


def test_projection_uses_only_the_three_latest_candidates_available_by_d_minus_one_at_18_utc():
    objects = [
        ObjectInfo(f"wmo/maxt/2026/11/06/YGUZ98_KWBN_20261106{hour:02}00", 10, "etag")
        for hour in range(14, 20)
    ]
    result = project(objects, date(2026, 11, 7), date(2026, 11, 7))
    assert result["total_objects"] == 3
    assert result["total_bytes"] == 30
    assert [key[-4:] for key in result["days"][0]["candidates"]] == ["1700", "1600", "1500"]


def test_a_missing_period_tries_older_candidates_and_ledgers_an_uncovered_day(tmp_path):
    path, obj, report, points, _ = real_data(tmp_path)
    objects = [
        replace(obj, key=obj.key.replace("202611060016", f"2026110600{minute:02}"))
        for minute in (1, 2, 3, 4)
    ]
    # All four are eligible, but their real fixture only covers a different day.
    day = points[0].period.start.date() + timedelta(days=1)
    inventory = project(objects, day, day)
    cache = Cache(tmp_path, path)
    result = run_backfill(inventory, cache, Store(tmp_path / "store"), report)
    assert len(cache.calls) == 3
    assert result["uncovered_days"] == 1
    assert (
        result["days"][0]["reason"] == "no qualifying period in at most three eligible candidates"
    )


def test_an_oversized_candidate_projection_stops_before_any_fetch(tmp_path):
    from kwb.ops.ndfd_survey import CAP_BYTES, SurveyCapExceeded

    cache = Cache(tmp_path, tmp_path / "never-fetched")
    with pytest.raises(SurveyCapExceeded):
        run_backfill(
            {"complete": True, "total_bytes": CAP_BYTES + 1},
            cache,
            Store(tmp_path / "store"),
            tmp_path / "lag.json",
        )
    assert cache.calls == []


def test_fetch_failures_are_ledgered_and_preserve_their_error_evidence(tmp_path):
    _, obj, report, points, _ = real_data(tmp_path)
    day = points[0].period.start.date() + timedelta(days=1)
    inventory = project([obj], day, day)

    class FailedCache(Cache):
        def fetch_object(self, obj):
            raise OSError("deliberate transport failure")

    output = tmp_path / "coverage.json"
    result = run_backfill(
        inventory,
        FailedCache(tmp_path, None),
        Store(tmp_path / "store"),
        report,
        checkpoint_path=output,
    )
    assert result["failed_objects"] == 1
    assert "deliberate transport failure" in result["object_failures"][0]["reason"]
    assert json.loads(output.read_text())["object_failures"] == result["object_failures"]


def test_resume_verifies_cache_integrity_and_reuses_published_forecasts(tmp_path, monkeypatch):
    from kwb.ops import ndfd_backfill

    path, obj, report, points, _ = real_data(tmp_path)
    day = points[0].period.start.date() + timedelta(days=1)
    inventory = project([obj], day, day)
    store = Store(tmp_path / "store")
    cache = Cache(tmp_path, path)
    run_backfill(inventory, cache, store, report)
    monkeypatch.setattr(
        ndfd_backfill, "decode_grib", lambda *a, **k: pytest.fail("Published object decoded again")
    )
    result = run_backfill(inventory, cache, store, report)
    assert result["reused_objects"] == 1
    assert len(cache.calls) == 2
