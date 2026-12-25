"""What a same-day prediction may use, where its probability may sit, and what trains it."""

import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from kwb.eval.sameday_selection import DELAYS, cases, first_decision, training_cases
from kwb.eval.scoring import crps
from kwb.forecast.baselines import NoPrediction
from kwb.forecast.sameday import (
    BASE_DELAY,
    CANDIDATES,
    DECISION_HOURS,
    Features,
    Parameters,
    SamedayForecaster,
    SamedayHigh,
    features,
    fit,
    integer_crps,
    observed_floor,
    sameday_decision_time,
)
from kwb.schemas import ClimateHigh, NBHForecast, Observation, nbh_key
from kwb.stations import climate_bounds, configured
from kwb.store import ClimateReader, NBHReader, ObservationReader

DAY = date(2026, 7, 15)
HORIZON = datetime(2027, 1, 1, tzinfo=UTC)
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
PARAMETERS = Parameters(bias=(0.5,) * 12, scale_base=(1.5,) * 3, scale_slope=0.5, bump=0.0)


@pytest.fixture(autouse=True)
def sameday_test_process(request, monkeypatch):
    """Keep scipy out of the parent process, whose memory the compactor tests measure."""
    if os.environ.get("KWB_SAMEDAY_TEST_PROCESS") == "1":
        return
    result = subprocess.run(
        [sys.executable, "-m", "pytest", request.node.nodeid, "-q"],
        env={**os.environ, "KWB_SAMEDAY_TEST_PROCESS": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(request.node, "obj", lambda **kwargs: None)


def report(valid_at, tenths, station="KNYC"):
    return Observation(
        station=station,
        valid_at=valid_at,
        available_at=valid_at + timedelta(minutes=30),
        availability_basis="metar_valid_plus_30m",
        is_original=True,
        temperature_tenths_c=tenths,
        metar="synthetic",
        requested_at=HORIZON,
        received_at=HORIZON,
        source_id="s",
        source_sha256="0" * 64,
    )


def card(cycle, temperatures, *, uploaded=timedelta(minutes=55), station="KNYC", spread=2):
    return NBHForecast(
        station=station,
        key=nbh_key(cycle),
        cycle_at=cycle,
        etag="e",
        last_modified=cycle + uploaded,
        available_at=cycle + uploaded + timedelta(minutes=5),
        availability_basis="s3_last_modified_plus_5m",
        temperature_f=tuple(temperatures),
        spread_f=(spread,) * 25,
        requested_at=HORIZON,
        received_at=HORIZON,
        source_id="s",
        card_sha256="0" * 64,
    )


def hourly(day=DAY, station="KNYC", tenths=lambda hour: 200 + 5 * hour):
    """Routine reports at :51, as real stations send them."""
    start, _ = climate_bounds(station, day)
    return [report(start + timedelta(hours=h, minutes=51), tenths(h), station) for h in range(24)]


def cards(day=DAY, station="KNYC", temperature=88):
    start, _ = climate_bounds(station, day)
    return [
        card(start + timedelta(hours=h - 2), [temperature] * 25, station=station)
        for h in DECISION_HOURS
    ]


def model(observations, nbh, *, station="KNYC", delay=BASE_DELAY, fitted_as_of=LONG_AGO):
    observations = sorted(observations, key=lambda r: r.valid_at)
    nbh = sorted(nbh, key=lambda r: r.cycle_at)
    return SamedayForecaster(
        {station: ObservationReader(station, observations, HORIZON)},
        {station: NBHReader(station, nbh, HORIZON)},
        {station: PARAMETERS},
        fitted_as_of=fitted_as_of,
        delay=delay,
    )


@pytest.mark.parametrize("hour", DECISION_HOURS)
@pytest.mark.parametrize("minutes", (30, 60, 90))
def test_nothing_that_arrives_after_the_decision_changes_a_prediction(hour, minutes):
    delay, as_of = timedelta(minutes=minutes), sameday_decision_time("KNYC", DAY, hour)
    observations, nbh = hourly(), cards()
    before = model(observations, nbh, delay=delay).predict("KNYC", DAY, as_of)
    # Every report still in transit under this delay becomes an extreme.
    changed = [
        r if r.valid_at + delay <= as_of else r.model_copy(update={"temperature_tenths_c": 500})
        for r in observations
    ]
    assert sum(a is not b for a, b in zip(observations, changed, strict=True)) >= 24 - hour
    # So does a newer card whose upload finished one minute too late to be used.
    late = card(as_of - timedelta(hours=1), [120] * 25, uploaded=timedelta(minutes=56))
    assert model(changed, [*nbh, late], delay=delay).predict("KNYC", DAY, as_of) == before
    # The same card uploaded a minute earlier does matter, so the check above is not idle.
    on_time = card(as_of - timedelta(hours=1), [120] * 25)
    assert model(changed, [*nbh, on_time], delay=delay).predict("KNYC", DAY, as_of) != before


def test_the_last_report_visible_at_the_decision_does_change_the_prediction():
    as_of = sameday_decision_time("KNYC", DAY, 12)
    observations = hourly()
    before = model(observations, cards()).predict("KNYC", DAY, as_of)
    observations[10] = observations[10].model_copy(update={"temperature_tenths_c": 400})
    after = model(observations, cards()).predict("KNYC", DAY, as_of)
    assert before != after and after.reached == pytest.approx(104.0)


def test_no_probability_falls_below_the_rounded_high_so_far_minus_one():
    for tenths in range(-150, 420, 7):
        high = tenths * 0.18 + 32
        for center in (high - 40, high, high + 5):
            dist = SamedayHigh(reached=high, center=center, scale=3.0)
            assert dist.cdf(observed_floor(high) - 1) == 0
            assert dist.cdf(observed_floor(high) - 0.001) == 0
    assert [observed_floor(x) for x in (79.4, 79.5, 80.4)] == [78, 79, 79]


def test_the_distribution_is_the_larger_of_the_high_so_far_and_the_remaining_forecast():
    dist = SamedayHigh(reached=80.2, center=78.0, scale=2.0)
    draws = np.maximum(80.2, np.random.default_rng(1).normal(78.0, 2.0, 400_000))
    for x in (79, 80, 81, 83):
        assert dist.cdf(x) == pytest.approx(np.mean(np.floor(draws + 0.5) <= x), abs=0.004)
    assert dist.cdf(80.99) == dist.cdf(80)


def test_a_feed_silent_for_ninety_minutes_gives_no_prediction_and_is_not_filled():
    as_of = sameday_decision_time("KNYC", DAY, 12)
    start, _ = climate_bounds("KNYC", DAY)
    for age, usable in ((90, True), (91, False)):
        rows = [report(start + timedelta(hours=1), 250)]
        rows.append(report(as_of - timedelta(minutes=age), 260))
        if usable:
            assert model(rows, cards()).predict("KNYC", DAY, as_of)
        else:
            with pytest.raises(NoPrediction, match="observation"):
                model(rows, cards()).predict("KNYC", DAY, as_of)
    # A report without a readable temperature does not count as a working feed.
    silent = [r.model_copy(update={"temperature_tenths_c": None}) for r in hourly()]
    with pytest.raises(NoPrediction, match="observation"):
        model(silent, cards()).predict("KNYC", DAY, as_of)


def test_a_missing_old_or_short_hourly_forecast_gives_no_prediction():
    as_of = sameday_decision_time("KNYC", DAY, 15)
    old = card(as_of - timedelta(hours=5), [88] * 25)
    for nbh in ([], [old]):
        with pytest.raises(NoPrediction, match="hourly forecast"):
            model(hourly(), nbh).predict("KNYC", DAY, as_of)
    assert model(hourly(), [card(as_of - timedelta(hours=4), [88] * 25)]).predict(
        "KNYC", DAY, as_of
    )


def test_decisions_stay_on_standard_time_through_both_clock_changes():
    # New York clocks changed on 2026-03-08 and 2026-11-01; standard noon is always 17:00 UTC.
    for day in (date(2026, 3, 7), date(2026, 3, 8), date(2026, 7, 15), date(2026, 11, 1)):
        as_of = sameday_decision_time("KNYC", day, 12)
        assert (as_of.astimezone(UTC).date(), as_of.astimezone(UTC).hour) == (day, 17)
        assert model(hourly(day), cards(day)).predict("KNYC", day, as_of)
        with pytest.raises(ValueError, match="standard time"):
            model(hourly(day), cards(day)).predict("KNYC", day, as_of - timedelta(hours=1))


def test_only_the_target_climate_day_sets_the_high_so_far_and_the_remaining_hours():
    as_of = sameday_decision_time("KNYC", DAY, 12)
    start, end = climate_bounds("KNYC", DAY)
    yesterday = report(start - timedelta(minutes=9), 450)
    temperatures = [
        120 if valid >= end else 88
        for valid in (as_of + timedelta(hours=lead - 2) for lead in range(1, 26))
    ]
    assert 120 in temperatures
    row = features(
        ObservationReader("KNYC", [yesterday, *hourly()], HORIZON),
        NBHReader("KNYC", [card(as_of - timedelta(hours=2), temperatures)], HORIZON),
        "KNYC",
        DAY,
        as_of,
    )
    assert row.high_so_far == pytest.approx(250 * 0.18 + 32) and row.remaining_high == 88


def test_the_hour_between_the_last_report_and_the_decision_counts_as_remaining():
    as_of = sameday_decision_time("KNYC", DAY, 12)
    # The card's first hour is 11:00; the last visible report is 10:51.
    nbh = [card(as_of - timedelta(hours=2), [99] + [88] * 24)]
    row = features(
        ObservationReader("KNYC", hourly(), HORIZON),
        NBHReader("KNYC", nbh, HORIZON),
        "KNYC",
        DAY,
        as_of,
    )
    assert row.last_observed_at < as_of - timedelta(hours=1) and row.remaining_high == 99


def climate(day, high, *, issued_after_end=timedelta(hours=7), station="KNYC"):
    _, end = climate_bounds(station, day)
    issued = end + issued_after_end
    return ClimateHigh(
        station=station,
        target_date=day,
        product_id=f"{issued:%Y%m%d%H%M}-KOKX-CDUS41-CLINYC",
        issued_at=issued,
        received_at=HORIZON,
        available_at=issued + timedelta(hours=24),
        availability_basis="product_issue_plus_24h",
        high_f=high,
        is_final=issued >= end,
        source_id="s",
        source_sha256="0" * 64,
        requested_at=HORIZON,
    )


def test_training_uses_only_earlier_days_whose_labels_were_visible_at_the_decision():
    before = date(2021, 3, 1)
    days = [before + timedelta(days=i) for i in range(-6, 3)]
    observations = [r for d in days for r in hourly(d)]
    nbh = [c for d in days for c in cards(d)]
    labels = [climate(d, 90) for d in days]
    # One report was issued five days late, so its label was not yet known.
    labels[1] = climate(days[1], 90, issued_after_end=timedelta(days=5))
    ledger = []
    rows = training_cases(
        ObservationReader("KNYC", observations, HORIZON),
        NBHReader("KNYC", nbh, HORIZON),
        ClimateReader(labels, HORIZON),
        "KNYC",
        before,
        delay=BASE_DELAY,
        ledger=ledger,
    )
    # The day before the decision has no visible label either: its report came that morning.
    assert {row.day for row, _ in rows} == {days[0], days[2], days[3], days[4]}
    hidden = {r["day"] for r in ledger if "not visible" in r["reason"]}
    assert {str(days[1]), str(days[5])} <= hidden


def test_parameters_cannot_be_used_before_the_labels_that_fitted_them_were_known():
    as_of = sameday_decision_time("KNYC", DAY, 9)
    fitted = first_decision("KNYC", DAY)
    assert model(hourly(), cards(), fitted_as_of=fitted).predict("KNYC", DAY, as_of)
    with pytest.raises(ValueError, match="newer"):
        late = fitted + timedelta(microseconds=1)
        model(hourly(), cards(), fitted_as_of=late).predict("KNYC", DAY, as_of)


def test_a_climate_high_below_the_floor_is_ledgered_and_every_decision_is_accounted_for():
    # At 15:00 the last visible report is 13:51, 26.5 C or 79.7 F, so the floor is 79.
    result = {}
    for high in (78, 79):
        ledger = []
        rows = cases(
            ObservationReader("KNYC", hourly(), HORIZON),
            NBHReader("KNYC", cards(), HORIZON),
            ClimateReader([climate(DAY, high)], HORIZON),
            "KNYC",
            [DAY],
            label_as_of=HORIZON,
            delay=BASE_DELAY,
            ledger=ledger,
        )
        assert len(rows) + len(ledger) == len(DECISION_HOURS)
        result[high] = [r["reason"] for r in ledger if r["hour"] == 15]
    assert result == {78: ["climate high below the observed floor"], 79: []}


def test_the_summed_crps_matches_the_shared_integrator():
    dists = [SamedayHigh(70.3, 74.1, 2.2), SamedayHigh(81.6, 76.0, 1.4), SamedayHigh(20, 45, 4)]
    labels = [73, 82, 39]
    summed = integer_crps(
        np.array([d.reached for d in dists]),
        np.array([d.center for d in dists]),
        np.array([d.scale for d in dists]),
        np.array(labels),
    )
    for dist, label, value in zip(dists, labels, summed, strict=True):
        low, high = dist.bounds(label)
        assert value == pytest.approx(crps(dist, label, lower=low, upper=high), abs=2e-3)


def simulated(truth, count=1500):
    rng = np.random.default_rng(3)
    rows = []
    for i in range(count):
        hour = DECISION_HOURS[i % 3]
        day = date(2021, 1, 1) + timedelta(days=i // 3)
        remaining, spread = int(rng.integers(60, 90)), float(rng.uniform(1, 4))
        row = Features(
            "KNYC",
            day,
            hour,
            remaining + float(rng.normal(-2, 3)),
            remaining,
            spread,
            HORIZON,
            HORIZON,
        )
        dist = truth.distribution(row)
        final = max(dist.reached, rng.normal(dist.center, dist.scale))
        rows.append((row, int(np.floor(final + 0.5))))
    return rows


def test_each_candidate_recovers_the_numbers_that_generated_its_data():
    monthly = tuple(float(m % 4) for m in range(12))
    truths = {
        "C1": Parameters((1.0,) * 12, (2.0,) * 3, 0.0, 0.0),
        "C2": Parameters((1.0,) * 12, (0.5,) * 3, 0.8, 0.0),
        "C3": Parameters((1.0,) * 12, (3.0, 2.0, 1.0), 0.0, 0.0),
        "C4": Parameters(monthly, (0.5,) * 3, 0.5, 0.0),
        "C5": Parameters((1.0,) * 12, (0.5,) * 3, 0.8, 1.0),
    }
    assert set(truths) == set(CANDIDATES)
    for name, truth in truths.items():
        found = fit(name, simulated(truth))
        assert found.bias == pytest.approx(truth.bias, abs=0.8)
        assert found.bump == pytest.approx(truth.bump, abs=0.25)
        for hour in range(3):
            assert found.scale_base[hour] + 2.5 * found.scale_slope == pytest.approx(
                truth.scale_base[hour] + 2.5 * truth.scale_slope, abs=0.35
            )


def test_a_fit_refuses_too_few_cases_or_more_than_one_station():
    rows = simulated(PARAMETERS, 200)
    with pytest.raises(ValueError, match="at least"):
        fit("C1", rows[:100])
    other = Features(**{**rows[0][0].__dict__, "station": "KAUS"})
    with pytest.raises(ValueError, match="one station"):
        fit("C1", [*rows, (other, 70)])


def test_the_committed_config_has_valid_parameters_for_every_station_and_delay():
    config = json.loads(Path("config/sameday1.json").read_text())
    assert config["candidate"] in CANDIDATES
    fitted = config["parameters_by_delay_minutes"]
    assert set(fitted) == {str(m) for m in DELAYS}
    for stations in fitted.values():
        assert set(stations) == set(configured())
        for values in stations.values():
            assert Parameters.from_dict(values).to_dict() == {
                k: tuple(v) if isinstance(v, list) else v for k, v in values.items()
            }
