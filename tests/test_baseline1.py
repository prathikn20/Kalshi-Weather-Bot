"""Point-in-time baseline boundaries on generated records and the real store."""

import json
import math
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kwb.eval.baseline1 import run_test, score_prediction, validate_selection_dates
from kwb.forecast.baselines import (
    CANDIDATES,
    Baseline1,
    Baseline1Config,
    ErrorRecord,
    FittedHigh,
    NoPrediction,
    decision_time,
    fit,
)
from kwb.schemas import ClimateHigh, NWSForecast
from kwb.store import ClimateReader, ForecastReader, Store


@pytest.fixture(autouse=True)
def baseline_test_process(request, monkeypatch):
    # Keep new early Arrow tests out of the parent used by compactor RSS tests.
    if os.environ.get("KWB_BASELINE_TEST_PROCESS") == "1":
        return
    result = subprocess.run(
        [sys.executable, "-m", "pytest", request.node.nodeid, "-q"],
        env={**os.environ, "KWB_BASELINE_TEST_PROCESS": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(request.node, "obj", lambda **kwargs: None)


def forecast(day, value=70, *, offset=0):
    issued = decision_time(day) - timedelta(minutes=45) + timedelta(hours=offset)
    kelvin = (value - 32) / 1.8 + 273.15
    return NWSForecast(
        station="KNYC",
        key=issued.strftime("wmo/maxt/%Y/%m/%d/YGUZ98_KWBN_%Y%m%d%H%M"),
        target_date=day,
        filename_time=issued,
        available_at=issued + timedelta(minutes=15),
        lag_seconds=900,
        lag_report="synthetic",
        lag_report_sha256="0" * 64,
        period_start=datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12),
        period_end=datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC),
        kelvin=kelvin,
        fahrenheit=(kelvin - 273.15) * 1.8 + 32,
        native_fahrenheit=value,
        packing_quantum_k=0.01,
        cell_row=1,
        cell_column=1,
        cell_centre_latitude=40.78,
        cell_centre_longitude=-73.97,
        object_sha256="1" * 64,
    )


def climate(day, high=70, *, final=True):
    issued = datetime.combine(
        day + timedelta(days=1 if final else 0), datetime.min.time(), UTC
    ) + timedelta(hours=6)
    return ClimateHigh(
        station="KNYC",
        target_date=day,
        product_id=issued.strftime("%Y%m%d%H%M") + "-KOKX-CDUS41-CLINYC",
        issued_at=issued,
        available_at=issued + timedelta(hours=24),
        received_at=issued + timedelta(days=500),
        requested_at=issued + timedelta(days=500) - timedelta(seconds=1),
        availability_basis="product_issue_plus_24h",
        high_f=high,
        is_final=final,
        source_id=str(day),
        source_sha256="2" * 64,
    )


def generated():
    start = date(2023, 1, 1)
    days = [start + timedelta(days=i) for i in range(85)]
    forecasts = [forecast(d) for d in days]
    labels = [climate(d, 70 + (i % 5) - 2) for i, d in enumerate(days)]
    horizon = datetime(2023, 5, 1, tzinfo=UTC)
    return days, forecasts, labels, horizon


def model_for(forecasts, labels, horizon):
    return Baseline1(
        ForecastReader(
            tuple(sorted(forecasts, key=lambda r: (r.filename_time, r.key, r.period_start))),
            horizon,
        ),
        ClimateReader(tuple(labels), horizon),
        CANDIDATES[0],
    )


def sample(dist):
    return [dist.cdf(x / 2) for x in range(100, 180)]


@settings(max_examples=8, deadline=None)
@given(delta=st.integers(min_value=-15, max_value=15))
def test_changing_future_rows_never_changes_predictions_in_generated_stores(delta):
    days, forecasts, labels, horizon = generated()
    target = days[65]
    cutoff = decision_time(target)
    expected = sample(model_for(forecasts, labels, horizon).predict("KNYC", target, cutoff))
    visible_f = [r for r in forecasts if r.available_at <= cutoff]
    visible_l = [r for r in labels if r.available_at <= cutoff]
    changed_f = visible_f + [
        forecast(r.target_date, 70 + delta) for r in forecasts if r.available_at > cutoff
    ]
    changed_l = visible_l + [
        climate(r.target_date, 70 + delta) for r in labels if r.available_at > cutoff
    ]
    for fs, ls in [(visible_f, visible_l), (changed_f, changed_l)]:
        assert sample(model_for(fs, ls, horizon).predict("KNYC", target, cutoff)) == expected


def test_changing_future_rows_never_changes_predictions_in_the_real_store():
    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "data/nws_forecasts/forecast-manifest.json").exists():
        pytest.skip("Mac-only real-store check; generated check runs in CI")
    target = date(2024, 10, 10)
    cutoff = decision_time(target)
    horizon = decision_time(date(2024, 10, 23))
    fs = Store(root / "data/nws_forecasts").get_forecasts("KNYC", horizon)
    ls = Store(root / "data/climate").get_climate_highs("KNYC", horizon)
    expected = sample(model_for(fs, ls, horizon).predict("KNYC", target, cutoff))
    changed_f = []
    for r in fs:
        if r.available_at > cutoff:
            kelvin = (90 - 32) / 1.8 + 273.15
            r = NWSForecast.model_validate(
                {
                    **r.model_dump(),
                    "native_fahrenheit": 90,
                    "kelvin": kelvin,
                    "fahrenheit": (kelvin - 273.15) * 1.8 + 32,
                }
            )
        changed_f.append(r)
    changed_l = [
        ClimateHigh.model_validate({**r.model_dump(), "high_f": 100})
        if r.available_at > cutoff
        else r
        for r in ls
    ]
    for a, b in [
        (changed_f, changed_l),
        ([r for r in fs if r.available_at <= cutoff], [r for r in ls if r.available_at <= cutoff]),
    ]:
        assert sample(model_for(a, b, horizon).predict("KNYC", target, cutoff)) == expected


def test_historical_errors_use_only_the_forecast_visible_at_the_original_decision_time():
    days, fs, ls, horizon = generated()
    target = days[70]
    before = model_for(fs, ls, horizon).prepare("KNYC", target, decision_time(target))[1]
    assert any(r.day == days[50] and r.error == ls[50].high_f - 70 for r in before)
    fs.append(forecast(days[50], 90, offset=2))
    after = model_for(fs, ls, horizon).prepare("KNYC", target, decision_time(target))[1]
    assert before == after


def test_forecasts_older_than_twelve_hours_produce_neither_predictions_nor_training_errors():
    days, fs, ls, horizon = generated()
    target = days[70]
    stale = days[50]
    fs = [forecast(r.target_date, offset=-13) if r.target_date == stale else r for r in fs]
    model = model_for(fs, ls, horizon)
    records = model.prepare("KNYC", target, decision_time(target))[1]
    assert stale not in {r.day for r in records}
    assert {
        "day": str(stale),
        "reason": "forecast older than 12 hours",
    } in model.last_training_ledger
    with pytest.raises(NoPrediction, match="older than 12 hours"):
        model.predict("KNYC", stale, decision_time(stale))
    # Exactly twelve hours is eligible.
    row = forecast(target, offset=-11)
    row = NWSForecast.model_validate(
        {**row.model_dump(), "lag_seconds": 0, "available_at": row.filename_time}
    )
    from kwb.forecast.baselines import latest_forecast

    assert latest_forecast([row], row.available_at + timedelta(hours=12)) == row
    with pytest.raises(NoPrediction):
        latest_forecast([row], row.available_at + timedelta(hours=12, microseconds=1))


def test_the_real_may_first_forecast_is_stale_and_is_ledgered():
    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "data/nws_forecasts/forecast-manifest.json").exists():
        pytest.skip("Mac-only real store")
    target = date(2024, 5, 1)
    later = date(2024, 6, 1)
    horizon = decision_time(later)
    model = Baseline1(
        Store(root / "data/nws_forecasts").forecast_reader("KNYC", horizon),
        Store(root / "data/climate").climate_reader("KNYC", horizon),
        CANDIDATES[0],
    )
    with pytest.raises(NoPrediction, match="older than 12 hours"):
        model.predict("KNYC", target, decision_time(target))
    model.predict("KNYC", later, horizon)
    assert {
        "day": str(target),
        "reason": "forecast older than 12 hours",
    } in model.last_training_ledger


@pytest.mark.parametrize("config", CANDIDATES)
def test_the_integer_high_cdf_obeys_probability_limits_and_inclusive_interval_arithmetic(config):
    records = [
        ErrorRecord(date(2022, 12, 1) + timedelta(days=i), i % 5 - 2, "key", "label")
        for i in range(70)
    ]
    dist = fit(70, records, date(2023, 1, 22), config)
    xs = [x / 8 for x in range(400, 720)]
    probabilities = [dist.cdf(x) for x in xs]
    assert all(0 <= v <= 1 for v in probabilities)
    assert probabilities == sorted(probabilities)
    assert dist.cdf(-math.inf) == 0 and dist.cdf(math.inf) == 1
    assert dist.cdf(70) == dist.cdf(70.999999)
    assert dist.cdf(70) > dist.cdf(69.999999)
    pmf = sum(dist.cdf(k) - dist.cdf(k - 1) for k in range(68, 73))
    assert dist.cdf(72) - dist.cdf(67) == pytest.approx(pmf)
    assert dist.cdf(70) == pytest.approx(
        sum(n * math.erfc((m - 70.5) / (dist.scale * math.sqrt(2))) / 2 for m, n in dist.components)
        / sum(n for _, n in dist.components)
    )


def test_nonfinal_and_unavailable_climate_highs_never_enter_the_error_set():
    days, fs, ls, horizon = generated()
    target = days[70]
    ls[30] = climate(days[30], 100, final=False)
    issue = decision_time(target) + timedelta(days=1)
    ls[40] = ClimateHigh.model_validate(
        {
            **ls[40].model_dump(),
            "issued_at": issue,
            "available_at": issue + timedelta(hours=24),
            "product_id": issue.strftime("%Y%m%d%H%M") + "-KOKX-CDUS41-CLINYC",
        }
    )
    records = model_for(fs, ls, horizon).prepare("KNYC", target, decision_time(target))[1]
    assert days[30] not in {r.day for r in records}
    assert days[40] not in {r.day for r in records}


def test_cached_store_reads_equal_plain_accessors_at_and_around_availability_boundaries(tmp_path):
    fs = Store(tmp_path / "forecasts")
    cs = Store(tmp_path / "climate")
    for i in range(6):
        day = date(2023, 1, 1) + timedelta(days=i)
        fs.publish_forecasts([forecast(day)])
        cs.publish_climate_highs([climate(day)])
    horizon = datetime(2023, 2, 1, tzinfo=UTC)
    fr = fs.forecast_reader("KNYC", horizon)
    cr = cs.climate_reader("KNYC", horizon)
    boundaries = [r.available_at for r in fs.get_forecasts("KNYC", horizon)] + [
        r.available_at for r in cs.get_climate_highs("KNYC", horizon)
    ]
    for boundary in boundaries:
        for offset in (-1, 0, 1):
            cutoff = boundary + timedelta(microseconds=offset)
            assert fr.get_forecasts("KNYC", cutoff) == fs.get_forecasts("KNYC", cutoff)
            assert cr.get_climate_highs("KNYC", cutoff) == cs.get_climate_highs("KNYC", cutoff)
    with pytest.raises(ValueError):
        fr.get_forecasts("KNYC", horizon + timedelta(microseconds=1))
    with pytest.raises(ValueError):
        cr.get_climate_highs("KNYC", horizon + timedelta(microseconds=1))


def test_candidate_selection_refuses_every_target_date_after_validation_end():
    validate_selection_dates([date(2024, 10, 23)])
    for days in [[date(2024, 10, 24)], [date(2023, 1, 1), date(2026, 1, 1)]]:
        with pytest.raises(ValueError):
            validate_selection_dates(days)


def test_every_successful_test_prediction_is_frozen_even_without_a_cli_label(tmp_path):
    dist = FittedHigh(70, ((70.0, 1),), 1.0, 70.0, 1.0, 30)
    model = SimpleNamespace(predict=lambda *a: dist, last_training_ledger=[])
    missing = SimpleNamespace(get_climate_highs=lambda *a: [])
    report = run_test(
        model,
        missing,
        [date(2023, 6, 2), date(2023, 6, 3)],
        datetime(2023, 6, 5, tzinfo=UTC),
        tmp_path,
        "synthetic-commit",
    )
    predictions = json.loads((tmp_path / "predictions.json").read_text())["predictions"]
    assert len(predictions) == 2 and report["frozen_predictions"] == 2
    assert report["summary"]["days_scored"] == 0
    with pytest.raises(FileExistsError):
        run_test(
            model,
            missing,
            [date(2023, 6, 2)],
            datetime(2023, 6, 5, tzinfo=UTC),
            tmp_path,
            "synthetic-commit",
        )


def test_all_candidates_enforce_the_minimum_and_approved_window_conventions():
    assert len(CANDIDATES) == 14
    config = Baseline1Config("normal", "trailing", 45)
    target = date(2023, 3, 1)
    assert config.contains(target - timedelta(days=45), target)
    assert not config.contains(target - timedelta(days=46), target)
    seasonal = Baseline1Config("normal", "seasonal", 30)
    assert seasonal.contains(date(2022, 12, 31), date(2023, 1, 1))
    assert seasonal.contains(date(2020, 2, 29), date(2023, 3, 1))
    records = [
        ErrorRecord(target - timedelta(days=i + 1), i % 5, "key", "label") for i in range(30)
    ]
    with pytest.raises(NoPrediction):
        fit(70, records[:29], target, config)
    assert fit(70, records, target, config).training_count == 30
    emp = fit(70, records, target, Baseline1Config("empirical", "trailing", 45))
    from statistics import stdev

    assert emp.scale == pytest.approx(stdev(r.error for r in records) * (4 / (3 * 30)) ** 0.2)
    point = fit(70, [ErrorRecord(r.day, 2, "key", "label") for r in records], target, config)
    assert point.cdf(71.99) == 0 and point.cdf(72) == 1
    assert score_prediction(point, 72, target)["crps"] == pytest.approx(0, abs=0.001)


def test_an_unbackfilled_decision_offset_raises():
    days, fs, ls, horizon = generated()
    target = days[70]
    with pytest.raises(ValueError, match="18:00"):
        model_for(fs, ls, horizon).predict(
            "KNYC", target, decision_time(target) + timedelta(seconds=1)
        )


def test_real_cached_reads_equal_plain_accessors_at_microsecond_boundaries():
    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "data/nws_forecasts/forecast-manifest.json").exists():
        pytest.skip("Mac-only real store")
    horizon = decision_time(date(2024, 10, 23))
    fs = Store(root / "data/nws_forecasts")
    cs = Store(root / "data/climate")
    fr = fs.forecast_reader("KNYC", horizon)
    cr = cs.climate_reader("KNYC", horizon)
    frows = fs.get_forecasts("KNYC", horizon)
    crows = cs.get_climate_highs("KNYC", horizon)
    boundaries = [r.available_at for r in frows[:: max(1, len(frows) // 4)]] + [
        r.available_at for r in crows[:: max(1, len(crows) // 4)]
    ]
    for boundary in boundaries:
        for delta in (-1, 0, 1):
            cutoff = boundary + timedelta(microseconds=delta)
            if cutoff > horizon:
                continue
            assert fr.get_forecasts("KNYC", cutoff) == fs.get_forecasts("KNYC", cutoff)
            assert cr.get_climate_highs("KNYC", cutoff) == cs.get_climate_highs("KNYC", cutoff)


def test_distribution_crps_matches_the_integer_cdf_sum():
    target = date(2023, 3, 1)
    records = [
        ErrorRecord(target - timedelta(days=i + 1), i % 7 - 3, "key", "label") for i in range(40)
    ]
    for family in ("normal", "empirical"):
        dist = fit(70, records, target, Baseline1Config(family, "trailing", 45))
        value = score_prediction(dist, 72, target)["crps"]
        expected = sum(
            dist.cdf(k) ** 2 if k < 72 else (1 - dist.cdf(k)) ** 2 for k in range(20, 120)
        )
        assert value == pytest.approx(expected, abs=0.001)
        assert FittedHigh.from_dict(json.loads(json.dumps(dist.to_dict()))).cdf(70) == dist.cdf(70)


def test_test_scoring_requires_the_exact_committed_selection(tmp_path, monkeypatch):
    from kwb.eval.baseline1 import verify_config_commit

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/baseline1.json"
    path.write_text("{}\n")
    git("add", "config/baseline1.json")
    git("commit", "-qm", "Record synthetic selection")
    commit = git("rev-parse", "HEAD")
    assert verify_config_commit(path, commit) == commit
    path.write_text('{"changed":true}\n')
    with pytest.raises(ValueError, match="differs"):
        verify_config_commit(path, commit)
