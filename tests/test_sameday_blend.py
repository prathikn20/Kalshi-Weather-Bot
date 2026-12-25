"""The one scoring: what each row may see, what is left out, and what counts as a pass."""

import subprocess
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from test_sameday_model import (
    HORIZON,
    PARAMETERS,
    cards,
    hourly,
    sameday_test_process,  # noqa: F401  Applies to every test here as well.
)

from kwb.eval import blend, sameday_blend
from kwb.eval.market_comparison import ComparisonStop
from kwb.eval.sameday_blend import (
    CONFIG,
    DELAYS,
    REHEARSAL,
    TEST,
    City,
    Window,
    choose_weight,
    committed_config,
    judge,
    panel,
    report,
)
from kwb.forecast.sameday import DECISION_HOURS, sameday_decision_time
from kwb.stations import climate_bounds
from kwb.store import NBHReader, ObservationReader

DAY = date(2026, 7, 15)
ONE_DAY = Window(DAY - timedelta(days=1), DAY - timedelta(days=1), DAY, DAY)
SERIES = "KXHIGHNY"
EVENT = SERIES + "-26JUL15"
BOUNDS = [(None, 83), (84, 85), (86, 87), (88, 89), (90, 91), (92, None)]


def markets(winner=3):
    opened = climate_bounds("KNYC", DAY)[0] - timedelta(hours=14)
    return [
        SimpleNamespace(
            ticker=f"{EVENT}-B{i}",
            event_ticker=EVENT,
            open_time=opened,
            label="yes" if i == winner else "no",
            label_status="labeled",
            lower_bound_f=low,
            upper_bound_f=high,
            lower_inclusive=True,
            upper_inclusive=True,
        )
        for i, (low, high) in enumerate(BOUNDS)
    ]


def candle(index, end, bid="0.15", ask="0.17"):
    return SimpleNamespace(
        ticker=f"{EVENT}-B{index}",
        end_period_at=end,
        available_at=end + timedelta(seconds=60),
        yes_bid_dollars=bid,
        yes_ask_dollars=ask,
    )


class Candles:
    def __init__(self, rows):
        self.rows = rows

    def get_event_candle_history(self, series, day, as_of):
        assert (series, day) == (SERIES, DAY)
        return [c for c in self.rows if c.available_at <= as_of]


def steady():
    """A quote for every bracket five minutes before each decision."""
    return [
        candle(i, sameday_decision_time("KNYC", DAY, hour) - timedelta(minutes=5))
        for hour in DECISION_HOURS
        for i in range(6)
    ]


def city(**changes):
    base = City(
        observations=ObservationReader("KNYC", hourly(), HORIZON),
        nbh=NBHReader("KNYC", cards(), HORIZON),
        labels={DAY: 88},
        settlements={DAY: markets()},
        candles=Candles(steady()),
    )
    return replace(base, **changes)


def build(value):
    return panel({"KNYC": value}, {"KNYC": PARAMETERS}, ONE_DAY, 30, fitted_for=DAY)


def test_a_price_that_becomes_visible_after_the_decision_never_changes_a_row():
    rows, _ = build(city())
    noon = sameday_decision_time("KNYC", DAY, 12)
    # This minute closes exactly at noon, so it is readable from 12:01.
    late = [candle(i, noon, bid="0.90", ask="0.92") for i in range(6)]
    assert build(city(candles=Candles(steady() + late[:1])))[0][12] == rows[12]
    seen = [candle(0, noon - timedelta(minutes=1), bid="0.90", ask="0.92")]
    assert build(city(candles=Candles(steady() + seen)))[0][12] != rows[12]


def test_every_station_day_and_hour_is_scored_or_ledgered_with_its_reason():
    cases = {
        "no settled markets": dict(settlements={}),
        "no final climate report": dict(labels={}),
        "no recent observation": dict(observations=ObservationReader("KNYC", [], HORIZON)),
        "no recent hourly forecast": dict(nbh=NBHReader("KNYC", [], HORIZON)),
        "missing bracket quote": dict(candles=Candles(steady()[1::6])),
    }
    for reason, change in cases.items():
        rows, ledger = build(city(**change))
        assert not any(rows.values())
        assert {r["reason"] for r in ledger if r["day"] == str(DAY)} == {reason}
        assert len(ledger) == 2 * len(DECISION_HOURS)
    rows, ledger = build(city())
    assert [len(rows[h]) for h in DECISION_HOURS] == [1, 1, 1] and len(ledger) == 3


def test_an_event_without_exactly_one_winner_stops_the_scoring():
    with pytest.raises(ComparisonStop, match="Incomplete"):
        build(city(settlements={DAY: markets()[:5]}))


def test_a_day_whose_climate_high_is_below_the_floor_is_marked_and_kept():
    rows, _ = build(city(labels={DAY: 78}))
    # The floor rises through the day: only the 15:00 decision has already seen 79.7 F.
    assert [rows[h][0]["below_floor"] for h in DECISION_HOURS] == [False, False, True]


def simulated(window, *, informative, seed=5):
    """The price knows part of the truth. An informative model knows a different part."""
    rng = np.random.default_rng(seed)
    rows = []
    for day in window.days():
        for station in ("KAUS", "KDEN", "KNYC"):
            seen, hidden = rng.normal(0, 1, 6), rng.normal(0, 1, 6)

            def softmax(x):
                p = np.exp(x - x.max())
                return p / p.sum()

            truth = softmax(1.5 * seen + 1.5 * hidden)
            noise = hidden if informative else rng.normal(0, 1, 6)
            keys = [f"b{i}" for i in range(6)]
            rows.append(
                dict(
                    station=station,
                    day=str(day),
                    settled_key=keys[rng.choice(6, p=truth)],
                    model=dict(zip(keys, softmax(1.5 * noise).tolist(), strict=True)),
                    market=dict(zip(keys, softmax(1.5 * seen).tolist(), strict=True)),
                )
            )
    return rows


SMALL = Window(date(2025, 1, 1), date(2025, 4, 30), date(2025, 5, 1), date(2025, 10, 31))


def test_the_weight_search_equals_the_existing_blend_test_on_its_own_dates():
    window = Window(
        blend.TUNE_START,
        blend.TUNE_START + timedelta(days=60),
        TEST.judge_start,
        TEST.judge_start + timedelta(days=30),
    )
    rows = simulated(window, informative=True)
    rows = [r for r in rows if r["day"] <= str(window.tune_end) or r["day"] >= "2026"]
    for uniform in (False, True):
        ours, theirs = (
            f(rows, *a, uniform=uniform)
            for f, a in ((choose_weight, (window,)), (blend.choose_weight, ()))
        )
        assert (ours["weight"], ours["mean_brier"]) == (theirs["weight"], theirs["mean_brier"])


def test_the_judged_dates_never_influence_the_weight():
    rows = simulated(SMALL, informative=True)
    changed = [dict(r, settled_key="b0") if r["day"] >= str(SMALL.judge_start) else r for r in rows]
    for uniform in (False, True):
        assert choose_weight(rows, SMALL, uniform=uniform) == choose_weight(
            changed, SMALL, uniform=uniform
        )
    with pytest.raises(ValueError, match="before the judged"):
        Window(date(2025, 1, 1), date(2025, 6, 1), date(2025, 6, 1), date(2025, 7, 1))


def test_a_model_with_new_information_passes_and_a_noise_model_does_not():
    assert judge(simulated(SMALL, informative=True), SMALL, resamples=300)["adds_information"]
    noise = judge(simulated(SMALL, informative=False), SMALL, resamples=300)
    assert not noise["adds_information"]


def verdict(monkeypatch, losing):
    """Run the report with a stand-in for the statistics: only `losing` rows fail."""

    def judged(rows, window, *, resamples):
        contrast = dict(p_negative=0.01)
        return dict(
            adds_information=not any(r["id"] in losing for r in rows),
            contrasts=dict(blend_minus_market=contrast, blend_minus_control=contrast),
        )

    monkeypatch.setattr(sameday_blend, "judge", judged)
    value = {}
    for delay in DELAYS:
        hours = {
            h: [dict(id=(delay, h, "kept"), below_floor=False)]
            + [dict(id=(delay, h, "low"), below_floor=True)]
            for h in DECISION_HOURS
        }
        value[delay] = hours, []
    return report(value, SMALL)


def test_a_pass_needs_the_noon_result_at_every_delay_and_not_the_secondary_hours(monkeypatch):
    assert verdict(monkeypatch, set())["passed"]
    for delay in DELAYS:
        assert not verdict(monkeypatch, {(delay, 12, "kept")})["passed"]
    result = verdict(monkeypatch, {(30, 9, "kept"), (30, 15, "kept")})
    assert result["passed"] and result["secondary_holm_p"] == {9: 0.02, 15: 0.02}
    with pytest.raises(ValueError, match="Every assumed"):
        report({30: ({}, [])}, SMALL)


def test_a_pass_that_depends_on_dropping_below_floor_days_is_not_a_pass(monkeypatch):
    result = verdict(monkeypatch, {(30, 12, "low")})
    noon = result["results"][30][12]
    assert noon["main"]["adds_information"] and noon["below_floor_days"] == 1
    assert not noon["with_below_floor_days"]["adds_information"] and not result["passed"]


def test_the_test_and_rehearsal_dates_are_fixed_and_do_not_overlap():
    assert (TEST.judge_start, TEST.judge_end) == (date(2026, 1, 1), date(2026, 12, 24))
    assert (TEST.tune_start, TEST.tune_end) == (blend.TUNE_START, blend.TUNE_END)
    assert REHEARSAL.judge_end < TEST.tune_start


def test_scoring_refuses_a_dirty_checkout_or_another_commit(monkeypatch):
    answers = {"status": "", "rev-parse": "abc\n"}
    monkeypatch.setattr(subprocess, "check_output", lambda args, **_: answers[args[1]])
    assert committed_config("abc")[0]["candidate"] and CONFIG.exists()
    with pytest.raises(ComparisonStop, match="named commit"):
        committed_config("abd")
    answers["status"] = " M src/kwb/pricing.py\n"
    with pytest.raises(ComparisonStop, match="clean"):
        committed_config("abc")
