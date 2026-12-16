"""CLI availability, revisions and strict raw boundaries on saved real responses."""

import copy
import gzip
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest

from kwb.collectors.climate import ClimateCollector
from kwb.parse.climate import coverage, parse
from kwb.schemas import ClimateHigh
from kwb.store import Store

FIXTURES = Path(__file__).parent / "fixtures/climate"
NOW = datetime(2026, 12, 20, tzinfo=UTC)


@pytest.fixture(autouse=True)
def climate_test_process(request, monkeypatch):
    """Keep Arrow allocations out of the parent used by compactor RSS tests.

    Linux carries resource usage through exec. Each unchanged property body runs
    in a child; the parent requires its successful exit and never imports Arrow.
    """
    if os.environ.get("KWB_CLIMATE_TEST_PROCESS") == "1":
        return
    result = subprocess.run(
        [sys.executable, "-m", "pytest", request.node.nodeid, "-q"],
        env={**os.environ, "KWB_CLIMATE_TEST_PROCESS": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(request.node, "obj", lambda **kwargs: None)


def fixture(year=2025):
    for path in FIXTURES.glob("*.gz"):
        env = json.loads(gzip.decompress(path.read_bytes()))
        if env["request_params"]["year"] == year:
            return env
    raise AssertionError("Missing fixture")


def save(tmp_path, env, index=0):
    env = copy.deepcopy(env)
    received = NOW + timedelta(seconds=index)
    env["received_at"] = received.isoformat()
    env["requested_at"] = (received - timedelta(seconds=1)).isoformat()
    path = tmp_path / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(env).encode()))
    return path


def one_row(tmp_path):
    store = Store(tmp_path / "store")
    parse([save(tmp_path / "raw", fixture(2022))], store)
    return store.get_climate_highs("KNYC", NOW)[0]


def revise(row, **changes):
    return ClimateHigh.model_validate({**row.model_dump(), **changes})


def test_unmodified_responses_are_archived_before_parsing_and_reruns_preserve_identical_rows(
    tmp_path,
):
    body = fixture(2022)["body"].encode()

    class Response(BytesIO):
        status = 200

    collector = ClimateCollector(
        tmp_path / "raw", open_url=lambda *a, **k: Response(body), now=lambda: NOW
    )
    paths = collector.collect("KNYC", [2022])
    assert json.loads(gzip.decompress(paths[0].read_bytes()))["body"].encode() == body
    store = Store(tmp_path / "store")
    parse(paths, store)
    before = {
        str(p.relative_to(store.root)): p.read_bytes() for p in store.root.rglob("*") if p.is_file()
    }
    rows = store.get_climate_highs("KNYC", NOW)
    parse(paths, store)
    assert rows == store.get_climate_highs("KNYC", NOW)
    assert before == {
        str(p.relative_to(store.root)): p.read_bytes() for p in store.root.rglob("*") if p.is_file()
    }


def test_climate_highs_become_visible_exactly_twenty_four_hours_after_product_issue(tmp_path):
    row = one_row(tmp_path)
    store = Store(tmp_path / "store")
    assert row.available_at == row.issued_at + timedelta(hours=24)
    assert row.received_at == NOW and row.available_at != NOW
    assert store.get_climate_highs("KNYC", row.available_at - timedelta(microseconds=1)) == []
    assert store.get_climate_highs("KNYC", row.available_at) == [row]
    assert store.get_climate_highs("KNYC", row.available_at + timedelta(microseconds=1)) == [row]
    assert store.get_climate_highs("KLAX", NOW) == []
    with pytest.raises(ValueError):
        store.get_climate_highs("KNYC", datetime(2026, 1, 1))  # noqa: DTZ001


def test_products_issued_before_climate_day_end_are_stored_but_never_used_as_labels(tmp_path):
    store = Store(tmp_path / "store")
    parse([save(tmp_path, fixture())], store)
    rows = store.get_climate_highs("KNYC", NOW)
    preliminary = [r for r in rows if not r.is_final]
    assert {str(r.target_date) for r in preliminary} == {"2025-06-18", "2025-11-13"}
    assert all(r.high_f is not None and r.label is None for r in preliminary)
    row = rows[0]
    end = datetime.combine(
        row.target_date + timedelta(days=1), datetime.min.time(), UTC
    ) + timedelta(hours=5)
    exact = revise(
        row,
        product_id=end.strftime("%Y%m%d%H%M") + "-KOKX-CDUS41-CLINYC",
        issued_at=end,
        available_at=end + timedelta(hours=24),
        is_final=True,
    )
    assert exact.label == row.high_f


def test_later_products_preserve_earlier_as_of_values_and_conflicting_highs_raise(tmp_path):
    row = one_row(tmp_path)
    store = Store(tmp_path / "store")
    issue = row.issued_at + timedelta(days=1)
    later = revise(
        row,
        product_id=issue.strftime("%Y%m%d%H%M") + "-KOKX-CDUS41-CLINYC",
        issued_at=issue,
        available_at=issue + timedelta(hours=24),
        source_id="later",
        high_f=70,
    )
    store.publish_climate_highs([later])
    assert store.get_climate_highs("KNYC", later.available_at - timedelta(microseconds=1)) == [row]
    assert store.get_climate_highs("KNYC", later.available_at) == [later]
    with pytest.raises(ValueError, match="Conflicting high"):
        store.publish_climate_highs([revise(later, source_id="conflict", high_f=71)])


def test_missing_days_and_missing_highs_are_reported_without_filling(tmp_path):
    env = fixture()
    body = json.loads(env["body"])
    body["results"][0]["high"] = "M"
    env["body"] = json.dumps(body)
    store = Store(tmp_path / "store")
    parse([save(tmp_path, env)], store)
    result = coverage(store, date(2025, 6, 1), date(2025, 6, 4), NOW)
    assert result["missing_days"] == ["2025-06-02", "2025-06-03"]
    assert result["missing_highs"] == ["2025-06-01"]
    assert result["stored_days"] == 2
    assert store.get_climate_highs("KNYC", NOW)[0].label is None


@pytest.mark.parametrize(
    "bad", ["station", "duplicate", "decimal", "string", "boolean", "unknown_field"]
)
def test_wrong_stations_duplicate_days_and_noninteger_highs_raise(tmp_path, bad):
    env = fixture(2022)
    body = json.loads(env["body"])
    row = body["results"][0]
    if bad == "station":
        row["station"] = "KLAX"
    elif bad == "duplicate":
        body["results"].append(row.copy())
    elif bad == "unknown_field":
        row["unexpected"] = 1
    else:
        row["high"] = {"decimal": 69.1, "string": "69", "boolean": True}[bad]
    env["body"] = json.dumps(body)
    with pytest.raises(ValueError):
        parse([save(tmp_path, env)], Store(tmp_path / "store"))


def test_a_real_cca_product_parses_and_keeps_its_full_identity(tmp_path):
    row = one_row(tmp_path)
    assert row.target_date == date(2022, 9, 28)
    assert row.product_id == "202209291704-KOKX-CDUS41-CLINYC-CCA"
    assert row.high_f == 69
    assert row.issued_at == datetime(2022, 9, 29, 17, 4, tzinfo=UTC)


@pytest.mark.parametrize("reverse", [False, True])
def test_a_correction_sharing_its_originals_issue_time_is_returned_regardless_of_input_order(
    tmp_path, reverse
):
    row = one_row(tmp_path)
    base = revise(
        row,
        product_id=row.product_id.removesuffix("-CCA"),
        high_f=68,
        source_id="base",
        received_at=NOW + timedelta(hours=1),
    )
    ccb = revise(
        row,
        product_id=row.product_id.removesuffix("A") + "B",
        high_f=70,
        source_id="ccb",
        received_at=NOW - timedelta(hours=1),
    )
    store = Store(tmp_path / "second-store")
    for r in [base, row, ccb] if not reverse else [ccb, row, base]:
        store.publish_climate_highs([r])
    assert store.get_climate_highs("KNYC", NOW) == [ccb]


@pytest.mark.parametrize("suffix", ["PAA", "P01", "CCY", "CCZ", "ZZZ", "CCA-extra", ""])
def test_an_unknown_suffix_raises(tmp_path, suffix):
    env = fixture(2022)
    body = json.loads(env["body"])
    body["results"][0]["product"] = "202209291704-KOKX-CDUS41-CLINYC-" + suffix
    env["body"] = json.dumps(body)
    with pytest.raises(ValueError):
        parse([save(tmp_path, env)], Store(tmp_path / "store"))


def test_different_suffix_types_at_the_same_issue_time_raise(tmp_path):
    row = one_row(tmp_path)
    with pytest.raises(ValueError, match="Different BBB"):
        Store(tmp_path / "store").publish_climate_highs(
            [revise(row, product_id=row.product_id.replace("CCA", "AAA"), source_id="amendment")]
        )
