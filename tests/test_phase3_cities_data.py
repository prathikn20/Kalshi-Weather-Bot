"""Multi-city data boundaries, exact NYC preservation and acquisition invariants."""

import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kwb.collectors.nbm_text import NBMTextCollector
from kwb.forecast.baseline2 import overnight_max
from kwb.ops.cities_data import CITIES, PRODUCTS, coverage_summary, seed_offset
from kwb.parse.nbm_text import parse_card
from kwb.schemas import NBMTextRaw
from kwb.stations import climate_bounds, configured
from kwb.store import Store

FIXTURES = Path("tests/fixtures/cities_nbm_survey")


def real_card(station="KPHL", product="NBP"):
    return NBMTextRaw.model_validate_json(
        (FIXTURES / (station + "-" + product + ".json")).read_bytes()
    )


@pytest.mark.parametrize(
    "station,hour",
    [
        (s, h)
        for s, h in [
            ("KAUS", 6),
            ("KMDW", 6),
            ("KDEN", 7),
            ("KLAX", 8),
            ("KMIA", 5),
            ("KNYC", 5),
            ("KPHL", 5),
        ]
    ],
)
def test_each_station_climate_day_uses_standard_time_on_both_sides_of_daylight_saving_changes(
    station, hour
):
    for day in [date(2026, 3, 7), date(2026, 3, 9), date(2026, 10, 31), date(2026, 11, 2)]:
        start, end = climate_bounds(station, day)
        assert start == datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=hour)
        assert end - start == timedelta(days=1)


@pytest.mark.parametrize("station", CITIES)
def test_real_station_survey_cards_parse_with_explicit_missing_client_receipt_metadata(station):
    for product in ("NBP", "NBS"):
        raw = real_card(station, product)
        row = parse_card(raw, date(2023, 2, 16), station=station)
        assert row.station == station and row.requested_at is None and row.received_at is None
        assert raw.original_client_receipt_missing and raw.archive_source_sha256
        assert row.source_id.startswith("survey-archive-receipt-missing:")
        assert row.available_at == raw.object.last_modified + timedelta(minutes=5)
        body = base64.b64decode(raw.body_base64)
        assert hashlib.sha256(body).hexdigest() == raw.source_sha256
        with pytest.raises(ValueError, match="explicit"):
            NBMTextRaw.model_validate(
                {**raw.model_dump(), "original_client_receipt_missing": False}
            )


@pytest.mark.parametrize("station", tuple(configured()))
def test_overnight_temperatures_match_the_climate_start_to_noon_formula_in_all_four_time_zones(
    station,
):
    row = SimpleNamespace(
        station=station, target_date=date(2026, 7, 10), tmp_06=90, tmp_09=20, tmp_12=30
    )
    expected = 30 if station in {"KDEN", "KLAX"} else 90
    assert overnight_max(row) == expected


def test_every_forecast_and_climate_accessor_filters_station_and_availability_before_selection(
    tmp_path,
):
    store = Store(tmp_path / "nbm")
    rows = []
    for station in CITIES:
        for product in ("NBP", "NBS"):
            row = parse_card(real_card(station, product), date(2023, 2, 16), station=station)
            store.publish_nbm_text([row])
            rows.append(row)
    for row in rows:
        accessor = store.get_nbp_forecasts if row.product == "NBP" else store.get_nbs_forecasts
        pinned = store.nbm_text_reader(row.station, row.available_at + timedelta(days=1))
        read = pinned.get_nbp_forecasts if row.product == "NBP" else pinned.get_nbs_forecasts
        for cutoff, expected in [
            (row.available_at - timedelta(microseconds=1), []),
            (row.available_at, [row]),
            (row.available_at + timedelta(microseconds=1), [row]),
        ]:
            assert accessor(row.station, cutoff) == read(row.station, cutoff) == expected
        assert accessor("KNYC", row.available_at) == []
    before = (tmp_path / "nbm/nbm-manifest.json").read_bytes()
    for row in rows:
        assert store.publish_nbm_text([row]) is False
    assert (tmp_path / "nbm/nbm-manifest.json").read_bytes() == before


def test_wrong_station_nbm_cards_cli_products_and_grid_cells_raise():
    import grib2io

    from kwb.parse.ndfd import ObjectInfo
    from kwb.parse.ndfd_decode import decode_grib, grid_spec, validate_station_cell
    from kwb.schemas import ClimateHigh
    from kwb.stations import get_station

    with pytest.raises(ValueError):
        parse_card(real_card(), date(2023, 2, 16), station="KNYC")
    with pytest.raises(ValueError, match="product"):
        ClimateHigh(
            station="KAUS",
            target_date=date(2023, 2, 16),
            product_id="202302170600-KOKX-CDUS41-CLINYC",
            issued_at=datetime(2023, 2, 17, 6, tzinfo=UTC),
            received_at=datetime(2023, 2, 18, 6, tzinfo=UTC),
            available_at=datetime(2023, 2, 18, 6, tzinfo=UTC),
            availability_basis="product_issue_plus_24h",
            high_f=60,
            is_final=True,
            source_id="test",
            source_sha256="0" * 64,
            requested_at=datetime(2023, 2, 18, 6, tzinfo=UTC),
        )
    provenance = json.loads(Path("tests/fixtures/ndfd_points/provenance.json").read_text())
    obj = ObjectInfo(provenance["key"], provenance["size"], "synthetic-fixture-etag")
    path = Path("tests/fixtures/ndfd_points/maxt.grib2")
    points = list(decode_grib(path, obj, [get_station("KNYC")], lag=timedelta(seconds=900)))
    with (
        grib2io.open(str(path), save_index=False, use_index=False) as messages,
        pytest.raises(ValueError, match="contain"),
    ):
        validate_station_cell(grid_spec(messages[0]), get_station("KLAX"), points[0].cell)


def test_every_city_product_and_target_has_one_usable_row_or_an_explicit_ledger_reason():
    days = [date(2021, 5, 1) + timedelta(days=i) for i in range(2054)]
    rows = [
        dict(station="KAUS", product=p, day=str(d), usable=True, reason=None)
        for d in days
        for p in PRODUCTS
    ]
    for row in rows:
        if row["day"] < str(days[102]) and row["product"] in ("NBP", "NBS"):
            row.update(usable=False, reason="missing")
    summary = coverage_summary(rows, days, stations=("KAUS",))["KAUS"]
    assert summary["missing_union"] == 102 and not summary["unusable"]
    rows[102 * 4].update(usable=False, reason="missing")
    assert coverage_summary(rows, days, stations=("KAUS",))["KAUS"]["unusable"]
    with pytest.raises(ValueError, match="exactly one"):
        coverage_summary(rows[:-1], days, stations=("KAUS",))
    with pytest.raises(ValueError, match="exactly one"):
        coverage_summary(rows + [rows[0]], days, stations=("KAUS",))


def test_station_seeds_use_the_same_object_nyc_position_and_nearest_paired_product_distance():
    raw = real_card()
    obj = raw.object
    positions = {("KNYC", obj.key, obj.etag): 22_623_788}
    pairs = [
        dict(
            station="KPHL", product="NBP", cycle_at=obj.cycle_at, distance=23_551_319 - 22_623_788
        ),
        dict(station="KPHL", product="NBS", cycle_at=obj.cycle_at, distance=1),
    ]
    assert seed_offset("KPHL", obj, positions, pairs, [])[0] == 23_551_319
    completed = [
        ("KPHL", "NBP", obj.cycle_at, 123),
        ("KPHL", "NBP", obj.cycle_at - timedelta(days=100), 999),
    ]
    assert seed_offset("KPHL", obj, {}, pairs, completed)[0] == 123


def test_missing_survey_client_times_cannot_make_normal_network_receipt_fields_optional():
    raw = real_card()
    value = raw.model_dump()
    value.update(
        original_client_receipt_missing=False, archive_source=None, archive_source_sha256=None
    )
    with pytest.raises(ValueError, match="explicit"):
        NBMTextRaw.model_validate(value)
    row = parse_card(raw, date(2023, 2, 16), station="KPHL")
    with pytest.raises(ValueError, match="receipt"):
        type(row).model_validate({**row.model_dump(), "source_id": "normal-network"})


def test_per_station_and_aggregate_object_caps_include_nyc_earlier_reads_before_network_calls(
    tmp_path,
):
    from kwb.parse.nbm_text import CardNotIsolated

    calls = []
    collector = NBMTextCollector(
        tmp_path / "raw", tmp_path / "state", open_url=lambda *a, **k: calls.append(True)
    )
    obj = real_card().object
    collector.db.execute(
        "INSERT INTO attempts(identity,reserved,object_key,station) VALUES(?,?,?,?)",
        ("old-nyc", 14_990_000, obj.key, "KNYC"),
    )
    with pytest.raises(CardNotIsolated, match="aggregate"):
        collector.read_range(obj, 100, 16_483, station="KPHL")
    assert calls == []
    other = NBMTextCollector(
        tmp_path / "raw2", tmp_path / "state2", open_url=lambda *a, **k: calls.append(True)
    )
    other.db.execute(
        "INSERT INTO attempts(identity,reserved,object_key,station) VALUES(?,?,?,?)",
        ("old-phl", 5_999_000, obj.key, "KPHL"),
    )
    with pytest.raises(CardNotIsolated, match="per-station"):
        other.read_range(obj, 100, 2099, station="KPHL")
    assert calls == []


def test_shared_object_ranges_are_downloaded_once_and_never_read_a_whole_file_in_pieces(tmp_path):
    from email.utils import format_datetime

    from kwb.parse.nbm_text import CardNotIsolated

    calls = []
    obj = real_card().object.model_copy(update={"object_size": 1_000_000})

    class Response:
        status = 206

        def __init__(self, request):
            span = request.get_header("Range").removeprefix("bytes=")
            self.start, self.end = map(int, span.split("-"))
            self.headers = {
                "ETag": obj.etag,
                "Last-Modified": format_datetime(obj.last_modified),
                "Content-Range": f"bytes {self.start}-{self.end}/{obj.object_size}",
            }

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, limit):
            return b" " * (self.end - self.start + 1)

    def transport(request, **kwargs):
        calls.append(request.full_url)
        return Response(request)

    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state", open_url=transport)
    a = collector.read_range(obj, 0, 499_999, station="KPHL")
    b = collector.read_range(obj, 0, 499_999, station="KDEN")
    assert a == b and len(calls) == 1
    with pytest.raises(CardNotIsolated, match="whole file"):
        collector.read_range(obj, 500_000, 999_999, station="KDEN")
    assert len(calls) == 1


@pytest.mark.parametrize("station", CITIES)
def test_real_cli_products_use_the_requested_station_and_its_own_climate_day_end(tmp_path, station):
    from kwb.parse.climate import parse

    paths = sorted((Path("tests/fixtures/cities_cli") / station).glob("*.json.gz"))
    assert len(paths) == 1
    store = Store(tmp_path / station)
    parse(paths, store, station=station)
    rows = store.get_climate_issuances(station, datetime.max.replace(tzinfo=UTC))
    assert len(rows) == 2
    for row in rows:
        assert row.station == station
        assert row.is_final == (row.issued_at >= climate_bounds(station, row.target_date)[1])
        assert row.available_at == row.issued_at + timedelta(hours=24)
        for cutoff, expected in [
            (row.available_at - timedelta(microseconds=1), False),
            (row.available_at, True),
            (row.available_at + timedelta(microseconds=1), True),
        ]:
            assert (row in store.get_climate_issuances(station, cutoff)) == expected
            assert store.get_climate_issuances("KNYC", cutoff) == []
    with pytest.raises(ValueError, match="station"):
        parse(paths, Store(tmp_path / "wrong"), station="KNYC")


def test_cached_only_ndfd_reads_cannot_fall_through_to_a_downloader(tmp_path):
    from kwb.collectors.ndfd_cache import NDFDCache
    from kwb.parse.ndfd import ObjectInfo

    calls = []
    cache = NDFDCache(tmp_path, http=SimpleNamespace(get=lambda *a, **k: calls.append(True)))
    obj = ObjectInfo("wmo/maxt/2023/02/15/YGUZ98_KWBN_202302151700", 1, "test")
    with pytest.raises(FileNotFoundError):
        cache.get_cached_object(obj)
    assert calls == []


def test_only_evidenced_native_fahrenheit_exceptions_are_allowed_up_to_ten_per_station(tmp_path):
    import csv

    from kwb.ops.cities_data import load_ndfd_exceptions

    path = tmp_path / "exceptions.csv"
    columns = ["station", "climate_date", "key", "reason", "evidence"]

    def save(n, reason="native-Fahrenheit reconstruction failed"):
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for i in range(n):
                writer.writerow(
                    dict(
                        station="KAUS",
                        climate_date=str(date(2023, 1, 1) + timedelta(days=i)),
                        key="wmo/maxt/2023/01/01/YGUZ98_KWBN_202301011700",
                        reason=reason,
                        evidence="saved-input-evidence.json",
                    )
                )

    save(10)
    assert len(load_ndfd_exceptions(path)) == 10
    save(11)
    with pytest.raises(ValueError, match="ten"):
        load_ndfd_exceptions(path)
    save(1, "some other failure")
    with pytest.raises(ValueError, match="Only"):
        load_ndfd_exceptions(path)


def test_secondary_observed_station_distances_follow_the_preferred_seed_and_completed_date(
    tmp_path,
):
    raw = real_card()
    reads = []
    collector = NBMTextCollector(tmp_path / "raw", tmp_path / "state")
    collector.station_hints.append(
        ("KPHL", "NBP", raw.object.cycle_at - timedelta(days=1), 500_000)
    )
    correct = raw.range_start

    def read(obj, start, end, *, station):
        reads.append(start)
        assert station == "KPHL"
        if start == correct - 8192:
            return raw
        return raw.model_copy(
            update={"body_base64": base64.b64encode(b" " * (end - start + 1)).decode()}
        )

    collector.read_range = read
    found = collector.fetch_card(
        raw.object, hint_offset=100_000, station="KPHL", secondary_offsets=[correct]
    )
    assert found == raw
    assert reads == [100_000 - 8192, 500_000 - 8192, correct - 8192]


def test_multi_station_ndfd_accessors_hide_other_stations_and_future_revisions(tmp_path):
    from kwb.ops.ndfd_backfill import stored_rows
    from kwb.parse.ndfd import ObjectInfo
    from kwb.parse.ndfd_decode import decode_grib
    from kwb.stations import get_station

    provenance = Path("tests/fixtures/ndfd_points/provenance.json")
    p = json.loads(provenance.read_text())
    obj = ObjectInfo(p["key"], p["size"], "synthetic-fixture-etag")
    digest = hashlib.sha256(provenance.read_bytes()).hexdigest()
    points = list(
        decode_grib(
            Path("tests/fixtures/ndfd_points/maxt.grib2"),
            obj,
            [get_station(s) for s in configured()],
            lag=timedelta(seconds=900),
        )
    )
    store = Store(tmp_path / "forecasts")
    for station in configured():
        rows = stored_rows(
            [p for p in points if p.station.station == station],
            900,
            provenance,
            digest,
            p["sha256"],
        )
        store.publish_forecasts(rows)
        future = []
        for row in rows:
            later = row.filename_time + timedelta(minutes=5)
            value = {
                **row.model_dump(),
                "filename_time": later,
                "available_at": later + timedelta(seconds=900),
                "key": row.key[:-12] + later.strftime("%Y%m%d%H%M"),
            }
            future.append(type(row).model_validate(value))
        store.publish_forecasts(future)
    for station in configured():
        visible = store.get_forecasts(station, points[0].available_at)
        assert visible and all(r.station == station for r in visible)
        assert all(r.filename_time == obj.filename_time for r in visible)
        reader = store.forecast_reader(station, points[0].available_at + timedelta(hours=1))
        assert reader.get_forecasts(station, points[0].available_at) == visible
        assert (
            store.get_forecasts(station, points[0].available_at - timedelta(microseconds=1)) == []
        )


def test_permitted_native_reconstruction_failures_do_not_erase_other_station_points(monkeypatch):
    import kwb.parse.ndfd_decode as module
    from kwb.parse.ndfd import NativeFahrenheitReconstructionError, ObjectInfo
    from kwb.stations import get_station

    p = json.loads(Path("tests/fixtures/ndfd_points/provenance.json").read_text())
    obj = ObjectInfo(p["key"], p["size"], "synthetic-fixture-etag")
    original = module.native_fahrenheit
    calls = [0]

    def one_failure(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            raise NativeFahrenheitReconstructionError("deliberate reconstruction failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "native_fahrenheit", one_failure)
    failures = []
    points = list(
        module.decode_grib(
            Path("tests/fixtures/ndfd_points/maxt.grib2"),
            obj,
            [get_station(s) for s in CITIES],
            lag=timedelta(seconds=900),
            native_failures=failures,
        )
    )
    assert len(points) == len(CITIES) - 1 and len(failures) == 1
    assert failures[0]["station"] == CITIES[0]
    monkeypatch.setattr(
        module,
        "native_fahrenheit",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("invalid input")),
    )
    with pytest.raises(ValueError, match="invalid input"):
        list(
            module.decode_grib(
                Path("tests/fixtures/ndfd_points/maxt.grib2"),
                obj,
                [get_station(s) for s in CITIES],
                lag=timedelta(seconds=900),
                native_failures=[],
            )
        )


def test_every_existing_nyc_row_and_revision_reads_back_identically_after_other_cities_are_added():
    import importlib.util

    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    before = root / "state/phase3-cities/nyc-before"
    if not before.exists():
        pytest.skip("Local complete-row oracle; generated station boundaries run in CI")
    spec = importlib.util.spec_from_file_location(
        "nyc_replay", "scripts/replay_phase3_cities_nyc.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name, rows in module.station_snapshot(root).items():
        assert rows == json.loads((before / (name + ".json")).read_bytes())["rows"]


def test_both_frozen_nyc_recipes_rebuild_every_existing_prediction_exactly():
    from kwb.forecast.baseline2 import Baseline2, Baseline2Config
    from kwb.forecast.baselines import Baseline1, Baseline1Config

    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "state/phase3-cities/nyc-before").exists():
        pytest.skip("Local frozen prediction oracle")
    horizon = datetime(2026, 12, 13, 18, tzinfo=UTC)
    forecasts = Store(root / "data/nws_forecasts").forecast_reader("KNYC", horizon)
    climate = Store(root / "data/climate").climate_reader("KNYC", horizon)
    nbm = Store(root / "data/nbm_text").nbm_text_reader("KNYC", horizon)
    one = Baseline1Config(**json.loads((root / "config/baseline1.json").read_bytes())["selected"])
    two = Baseline2Config.from_dict(
        json.loads((root / "config/baseline2.json").read_bytes())["selected"]
    )
    for model, previous in [
        (Baseline1(forecasts, climate, one), "state/phase2-finish/pr2-test"),
        (Baseline2(nbm, forecasts, climate, two), "state/phase3-baseline2/pr2-test"),
    ]:
        frozen = Store(root / previous).get_frozen_predictions("KNYC", datetime.now(UTC))
        for row in frozen:
            dist = model.predict(
                "KNYC", date.fromisoformat(row["day"]), datetime.fromisoformat(row["as_of"])
            )
            assert json.loads(json.dumps(dist.to_dict())) == row["distribution"]


def test_completed_multi_city_runs_repeat_no_download_and_preserve_identical_accounting(
    tmp_path, monkeypatch
):
    import kwb.ops.cities_data as module

    class Collector:
        def __init__(self, *args):
            self.requests = 0

        def counts(self):
            return dict(requests=self.requests, bytes=self.requests * 100)

        def fetch_card(self, *args, **kwargs):
            raise AssertionError("The completed coordinator must not call the network")

    calls = []

    def choose(collector, store, product, day, **kwargs):
        calls.append((product, day))
        collector.requests += 1
        return dict(
            day=str(day),
            product=product,
            usable=False,
            ledger=[dict(reason="fixture missing input")],
        )

    monkeypatch.setattr(module, "NBMTextCollector", Collector)
    monkeypatch.setattr(module, "CITIES", ("KPHL",))
    monkeypatch.setattr(module, "target_dates", lambda: [date(2023, 2, 16)])
    monkeypatch.setattr(module, "prime_archives", lambda *a: ({}, []))
    monkeypatch.setattr(module, "choose_day", choose)
    (tmp_path / "state/phase3-cities").mkdir(parents=True)
    module.run_nbm(tmp_path, pilot=False)
    first = json.loads((tmp_path / "state/phase3-cities/nbm-backfill.json").read_bytes())
    assert first["request_delta"] == 2 and len(calls) == 2
    module.run_nbm(tmp_path, pilot=False, report_name="nbm-rerun.json")
    second = json.loads((tmp_path / "state/phase3-cities/nbm-rerun.json").read_bytes())
    assert len(calls) == 2 and second["request_delta"] == second["byte_delta"] == 0
    assert first["rows"] == second["rows"] and second["fresh_cards"] == 0
    assert first == json.loads((tmp_path / "state/phase3-cities/nbm-backfill.json").read_bytes())


def test_every_published_new_station_card_replays_exactly_from_its_pinned_raw_identity(
    tmp_path, monkeypatch
):
    import kwb.ops.cities_data as module

    monkeypatch.setattr(module, "CITIES", ("KPHL",))
    cache = tmp_path / "state/phase3-baseline2/acquisition/cards"
    cache.mkdir(parents=True)
    (tmp_path / "state/phase3-cities").mkdir(parents=True)
    store = Store(tmp_path / "data/nbm_text")
    for product in ("NBP", "NBS"):
        raw = real_card("KPHL", product)
        identity = "KPHL-" + hashlib.sha256((raw.object.key + raw.object.etag).encode()).hexdigest()
        (cache / (identity + ".json")).write_text(raw.model_dump_json())
        store.publish_nbm_text([parse_card(raw, date(2023, 2, 16), station="KPHL")])
    module.audit_nbm_replay(tmp_path)
    first = json.loads((tmp_path / "state/phase3-cities/nbm-replay.json").read_bytes())
    module.audit_nbm_replay(tmp_path)
    assert first == json.loads((tmp_path / "state/phase3-cities/nbm-replay.json").read_bytes())
    assert first["rows"] == 2 and first["request_delta"] == 0
    original = module.parse_card

    def corrupted(*args, **kwargs):
        row = original(*args, **kwargs)
        return row.model_copy(update={"source_id": "deliberately changed"})

    monkeypatch.setattr(module, "parse_card", corrupted)
    with pytest.raises(RuntimeError, match="retained raw replay changed"):
        module.audit_nbm_replay(tmp_path)


def test_final_archive_recovery_updates_selected_input_accounting_without_erasing_failed_attempts(
    tmp_path, monkeypatch
):
    import sqlite3

    import kwb.ops.cities_data as module

    day = date(2023, 2, 16)
    monkeypatch.setattr(module, "CITIES", ("KPHL",))
    monkeypatch.setattr(module, "target_dates", lambda: [day])
    state = tmp_path / "state/phase3-cities"
    state.mkdir(parents=True)
    store = Store(tmp_path / "data/nbm_text")
    ledger = [dict(reason="six MB per-station/object search cap reached", isolation_failure=True)]
    with sqlite3.connect(state / "nbm-completion.sqlite") as checkpoint:
        checkpoint.execute("CREATE TABLE completed (station,product,day,payload)")
        for product in ("NBP", "NBS"):
            row = parse_card(real_card("KPHL", product), day, station="KPHL")
            store.publish_nbm_text([row])
            saved = dict(station="KPHL", product=product, day=str(day), usable=False, ledger=ledger)
            checkpoint.execute(
                "INSERT INTO completed VALUES(?,?,?,?)",
                ("KPHL", product, str(day), json.dumps(saved)),
            )
    module.reconcile_nbm_accounting(tmp_path, store)
    before = (state / "nbm-finalize-accounting.json").read_bytes()
    rows = json.loads(before)["rows"]
    assert len(rows) == 2
    assert all(
        r["usable"] and r["recovered_from_completed_raw"] and r["ledger"] == ledger for r in rows
    )
    assert all(not r["acquisition_selection"]["usable"] for r in rows)
    module.reconcile_nbm_accounting(tmp_path, store)
    assert (state / "nbm-finalize-accounting.json").read_bytes() == before


def test_data_workers_share_disk_reservations_and_refuse_eight_gb_and_twelve_gb_boundaries(
    tmp_path,
):
    from kwb.ops.download_budget import TaskDiskBudget

    free = [25_000_000_000]
    budget = TaskDiskBudget(tmp_path, free_bytes=lambda: free[0])
    budget.check()
    free[0] = 17_000_000_000
    budget.check()
    with pytest.raises(RuntimeError, match="eight GB"):
        budget.check(1)
    with pytest.raises(RuntimeError, match="eight GB"), budget.reserve(1):
        pass
    other = TaskDiskBudget(tmp_path / "other", free_bytes=lambda: free[0], cap=99_000_000_000)
    other.check()
    free[0] = 12_000_000_000
    other.check()
    with pytest.raises(RuntimeError, match="twelve GB"):
        other.check(1)
    free[0] = 20_000_000_000
    with other.reserve(7_000_000_000):
        shared = TaskDiskBudget(tmp_path / "other", free_bytes=lambda: free[0], cap=99_000_000_000)
        with pytest.raises(RuntimeError, match="twelve GB"):
            shared.check(1_000_000_001)


def test_a_data_disk_stop_prevents_any_nbm_network_request(tmp_path):
    from kwb.ops.download_budget import TaskDiskBudget

    calls = []
    collector = NBMTextCollector(
        tmp_path / "raw", tmp_path / "state", open_url=lambda *a, **k: calls.append(True)
    )
    collector.budget = TaskDiskBudget(tmp_path / "budget", free_bytes=lambda: 11_000_000_000)
    with pytest.raises(RuntimeError, match="twelve GB"):
        collector.read_range(real_card().object, 100, 2099, station="KPHL")
    assert calls == []


def test_resuming_cli_acquisition_uses_completed_raw_responses_without_a_network_request(tmp_path):
    import shutil

    from kwb.collectors.climate import ClimateCollector

    raw = tmp_path / "raw"
    paths = {}
    for station in CITIES:
        fixture = next((Path("tests/fixtures/cities_cli") / station).glob("*.json.gz"))
        destination = raw / fixture.name[:10] / fixture.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixture, destination)
        paths[station] = destination
    before = {s: hashlib.sha256(p.read_bytes()).hexdigest() for s, p in paths.items()}
    calls = []
    collector = ClimateCollector(raw, open_url=lambda *a, **k: calls.append(True))
    for station in CITIES:
        assert collector.collect(station, [2023]) == [paths[station]]
        assert collector.collect(station, [2023]) == [paths[station]]
    assert calls == []
    assert before == {s: hashlib.sha256(p.read_bytes()).hexdigest() for s, p in paths.items()}
