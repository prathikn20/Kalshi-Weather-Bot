"""Predeclared synthetic experiments and generalized comparison boundaries."""

import copy
import random
from datetime import date, timedelta
from statistics import fmean

import pytest

from kwb.eval import blend, market_comparison


def probabilities(correct, key=0):
    return {str(i): correct if i == key else (1 - correct) / 5 for i in range(6)}


def synthetic_panel(train=20, evaluation=30, *, model=0.9, market=0.4):
    return [
        dict(
            day=str(start + timedelta(days=i)),
            station=s,
            settled_key="0",
            model=probabilities(model),
            market=probabilities(market),
        )
        for start, count in ((date(2025, 10, 1), train), (date(2026, 1, 1), evaluation))
        for i in range(count)
        for s in ("KAUS", "KDEN", "KMIA")
    ]


def test_changing_or_adding_any_2026_row_cannot_change_a_selected_blend_weight():
    panel = synthetic_panel(train=1, evaluation=100, model=0.1, market=0.8)
    before = blend.choose_weight(panel)
    changed = copy.deepcopy(panel)
    for row in changed:
        if row["day"] >= "2026-01-01":
            row["model"] = probabilities(1)
    changed.append(dict(changed[-1], day="2026-12-14"))
    assert blend.choose_weight(changed) == before
    assert before["weight"] == 0 and before["last_date"] < "2026-01-01"


def test_model_market_blends_and_uniform_control_use_identical_dates_cities_and_brackets():
    panel = synthetic_panel()
    reports = {}
    for station in ("KAUS", "KDEN", "KMIA"):
        reports[station] = dict(
            rows=[
                dict(
                    day=r["day"],
                    settled_key=r["settled_key"],
                    brackets=[dict(ticker=t) for t in r["market"]],
                    model_probabilities=r["model"],
                    market_probabilities=r["market"],
                )
                for r in panel
                if r["station"] == station
            ]
        )
    result = blend.aligned_panel(reports, list(reports))
    assert result == sorted(panel, key=lambda r: (r["day"], r["station"]))
    broken = copy.deepcopy(reports)
    model = broken["KAUS"]["rows"][0]["model_probabilities"]
    model["foreign-bracket"] = model.pop("5")
    with pytest.raises(ValueError, match="same six brackets"):
        blend.aligned_panel(broken, list(broken))
    with pytest.raises(ValueError, match="KNYC"):
        blend.aligned_panel({"KNYC": reports["KAUS"]}, ["KNYC"])
    report = blend.evaluate_blend(result, 0.5, 0.5, resamples=31)
    assert all(r["cities"] == ["KAUS", "KDEN", "KMIA"] for r in report["daily"])
    assert {r["day"] for r in report["daily"]} == {
        r["day"] for r in panel if r["day"] >= "2026-01-01"
    }


def test_every_blended_distribution_sums_to_one_within_the_shared_probability_tolerance():
    model, market = probabilities(0.95), probabilities(0.2)
    for k in range(101):
        p = blend.blend_probabilities(model, market, k / 100)
        assert abs(sum(p.values()) - 1) <= 1e-9
        assert all(0 <= value <= 1 for value in p.values())
    with pytest.raises(ValueError):
        blend.blend_probabilities(dict(model, **{"0": 1.1}), market, 0)


def test_the_primary_test_finds_weather_information_beyond_prices_and_uniform_control():
    result = blend.experiment(synthetic_panel(model=1), resamples=211)
    assert result["selection"]["weight"] == 1
    assert result["evaluation"]["weather_information"]
    assert result["evaluation"]["contrasts"]["blend_minus_market"]["interval_95"][1] < 0
    assert result["evaluation"]["contrasts"]["blend_minus_control"]["interval_95"][1] < 0


def test_a_noisy_copy_of_market_prices_does_not_claim_weather_information():
    panel = synthetic_panel(train=60, evaluation=60, model=0.4, market=0.4)
    for i, row in enumerate(panel):
        row["model"] = probabilities(0.4 + (0.1 if i % 2 else -0.1))
    result = blend.experiment(panel, resamples=211)
    assert not result["evaluation"]["weather_information"]
    # A uniform forecast can recalibrate an overconfident market without weather information.
    uniform = synthetic_panel(model=1 / 6, market=0.05)
    for row in uniform:
        row["model"] = {t: 1 / 6 for t in row["market"]}
    control = blend.experiment(uniform, resamples=211)
    assert control["evaluation"]["contrasts"]["blend_minus_market"]["interval_95"][1] < 0
    assert not control["evaluation"]["weather_information"]
    assert "recalibration" in control["evaluation"]["interpretation"]


def test_within_date_averages_and_date_bootstrap_match_an_independent_small_reference():
    panel = synthetic_panel(train=3, evaluation=8)
    panel = [r for r in panel if r["station"] != "KMIA" or r["day"].endswith("01")]
    for row in panel:
        row["model"] = probabilities({"KAUS": 0.9, "KDEN": 0.6, "KMIA": 0.05}[row["station"]])
    selection = blend.choose_weight(panel)
    reference_losses = []
    for k in range(101):
        days = {}
        for row in panel:
            if row["day"] < "2026-01-01":
                p = {
                    t: k / 100 * row["model"][t] + (1 - k / 100) * row["market"][t]
                    for t in row["market"]
                }
                value = fmean((p[t] - int(t == row["settled_key"])) ** 2 for t in p)
                days.setdefault(row["day"], []).append(value)
        reference_losses.append(fmean(fmean(values) for values in days.values()))
    assert selection["grid_losses"] == pytest.approx(reference_losses, abs=1e-15)
    assert selection["weight"] == min(range(101), key=lambda k: (reference_losses[k], k)) / 100
    evaluated = blend.evaluate_blend(panel, 0.5, 0.1, min_cities=1, resamples=31)
    for day in evaluated["daily"]:
        subset = [r for r in panel if r["day"] == day["day"]]
        independent = []
        for row in subset:
            p = {t: 0.5 * row["model"][t] + 0.5 * row["market"][t] for t in row["market"]}
            independent.append(
                fmean(
                    (p[t] - int(t == row["settled_key"])) ** 2
                    - (row["market"][t] - int(t == row["settled_key"])) ** 2
                    for t in p
                )
            )
        assert day["blend_minus_market"] == pytest.approx(fmean(independent), abs=1e-15)
    values = [-0.1, 0.02, 0.3, -0.4, 0.05, 0.02, 0.1, 0.2]
    rng, reference = random.Random(20261216), []
    for _ in range(73):
        drawn = []
        while len(drawn) < len(values):
            start = rng.randrange(len(values))
            drawn += [values[(start + j) % len(values)] for j in range(7)]
        reference.append(fmean(drawn[: len(values)]))
    actual = market_comparison.circular_block_means(values, seed=20261216, resamples=73)
    assert actual == reference
    result = blend.inference(values, resamples=73)
    assert result["mean_difference"] == fmean(values)
    assert result["interval_95"] == [
        market_comparison.percentile(reference, p) for p in (0.025, 0.975)
    ]
    assert (
        result["p_two_sided"]
        == (1 + sum(abs(v - fmean(values)) >= abs(fmean(values)) for v in reference)) / 74
    )
    assert (
        result["p_negative"]
        == (1 + sum(v - fmean(values) <= fmean(values) for v in reference)) / 74
    )


def test_holm_adjustment_matches_the_hand_worked_example_and_preserves_input_order():
    assert blend.holm_adjust([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert blend.holm_adjust([0.9, 0.01, 0.2, 0.02]) == pytest.approx([0.9, 0.04, 0.4, 0.06])
    assert blend.holm_adjust([1, 1]) == [1, 1]
    for values in ([-0.1], [float("nan")], [1.01]):
        with pytest.raises(ValueError):
            blend.holm_adjust(values)


def test_identical_forecasts_choose_zero_weight_and_show_no_added_information():
    result = blend.experiment(synthetic_panel(model=0.4, market=0.4), resamples=71)
    assert result["selection"]["weight"] == 0
    assert result["evaluation"]["market_verdict"] == "no added information"
    assert not result["evaluation"]["weather_information"]
    zero = blend.inference([0.0] * 20, resamples=71)
    assert zero["p_two_sided"] == zero["p_negative"] == 1


def test_primary_evaluation_needs_three_cities_and_percentage_bounds_scale_the_interval():
    panel = [r for r in synthetic_panel() if r["station"] == "KAUS"]
    assert blend.choose_weight(panel)["dates"] == 20
    with pytest.raises(ValueError, match="fixed city-count"):
        blend.evaluate_blend(panel, 0.5, 0.1, resamples=31)
    result = blend.evaluate_blend(synthetic_panel(), 0.5, 0.1, resamples=31)
    contrast = result["contrasts"]["blend_minus_market"]
    assert contrast["interval_as_percent_market_mean_brier"] == [
        100 * v / result["market_mean_brier"] for v in contrast["interval_95"]
    ]


@pytest.mark.parametrize("a,b", [(False, True), (True, False), (False, False)])
def test_a_failed_city_gate_removes_the_city_before_any_candle_score_is_computed(a, b):
    from kwb.eval.cities import gated_city_call

    calls = []
    with pytest.raises(market_comparison.ComparisonStop, match="gate"):
        gated_city_call(dict(passed=a), dict(passed=b), lambda: calls.append(True))
    assert calls == []
    assert gated_city_call(dict(passed=True), dict(passed=True), lambda: "scored") == "scored"


def test_a_second_test_scoring_for_a_city_is_refused_even_with_a_different_output_path(
    tmp_path, monkeypatch
):
    from kwb.eval import cities

    calls = []
    monkeypatch.setattr(cities, "fixed_models", lambda *args: (dict(baseline2=None), None))
    monkeypatch.setattr(
        cities, "score_test", lambda *args, **kwargs: calls.append(kwargs["station"]) or "frozen"
    )
    assert cities.score_city(tmp_path, "KAUS", tmp_path / "first", "frozen-analysis") == "frozen"
    with pytest.raises(FileExistsError):
        cities.score_city(tmp_path, "KAUS", tmp_path / "second", "frozen-analysis")
    assert calls == ["KAUS"]
    with pytest.raises(ValueError, match="cannot change"):
        cities.score_city(tmp_path, "KDEN", tmp_path / "third", "altered-analysis")
    cities.score_city(tmp_path, "KDEN", tmp_path / "third", "frozen-analysis")
    assert calls == ["KAUS", "KDEN"]


def test_all_successful_city_predictions_are_persisted_before_any_scoring_label_lookup(tmp_path):
    import json
    from datetime import UTC, datetime

    from kwb.eval.baseline1 import run_test
    from kwb.forecast.baseline2 import IntegerNormalHigh

    days = [date(2025, 1, 1), date(2025, 1, 2)]

    class Model:
        last_training_ledger = []

        def predict(self, station, day, as_of):
            assert station == "KAUS"
            return IntegerNormalHigh(70, 2, 70, 180)

    class Climate:
        def get_climate_highs(self, station, now):
            assert station == "KAUS"
            frozen = json.loads((tmp_path / "predictions.json").read_bytes())["predictions"]
            assert [row["day"] for row in frozen] == [str(d) for d in days]
            return []

    report = run_test(
        Model(), Climate(), days, datetime.now(UTC), tmp_path, "chosen", station="KAUS"
    )
    assert report["frozen_predictions"] == 2 and report["rows"] == []


def test_city_validation_and_prediction_setup_use_only_the_frozen_recipe_and_own_station_history(
    monkeypatch,
):
    from datetime import UTC, datetime
    from pathlib import Path

    from kwb.eval import cities

    calls = []

    class Source:
        def __init__(self, path):
            self.path = path

        def forecast_reader(self, station, cutoff):
            calls.append((str(self.path), station, cutoff))
            return self

        climate_reader = forecast_reader
        nbm_text_reader = forecast_reader

    monkeypatch.setattr(cities, "Store", Source)
    cutoff = datetime(2025, 1, 1, tzinfo=UTC)
    models, _ = cities.fixed_models(Path("/unused"), "KLAX", cutoff, cutoff)
    assert len(calls) == 3 and all(station == "KLAX" for _, station, _ in calls)
    assert models["baseline2"].config.to_dict() == dict(
        family="emos", inputs=["ndfd", "txnmn", "txn", "excess"], days=None
    )
    monkeypatch.setattr(cities, "sha", lambda path: "wrong")
    with pytest.raises(ValueError, match="recipe changed"):
        cities.fixed_models(Path("/unused"), "KLAX", cutoff, cutoff)


def test_quote_only_gate_references_never_load_distributions_or_compute_scores(monkeypatch):
    from datetime import UTC, datetime

    from test_market_comparison import stores

    from kwb.eval import market_comparison as module

    day = date(2026, 10, 10)
    snapshots, predictions, _ = stores([day])

    def forbidden(*args, **kwargs):
        pytest.fail("Quote-only eligibility attempted a forecast or score")

    monkeypatch.setattr(module, "fair_values", forbidden)
    monkeypatch.setattr(module, "brier_score", forbidden)
    monkeypatch.setattr(module, "ranked_probability_score", forbidden)
    reference = module.collected_reference_quotes(
        snapshots, [day], datetime(2026, 12, 16, tzinfo=UTC), frozenset()
    )
    assert len(reference["rows"]) == 1 and len(reference["rows"][0]["quotes"]) == 6
    assert reference["ledger"] == []


def test_both_existing_comparison_loops_thread_the_requested_city_and_series_to_every_accessor():
    from datetime import timedelta
    from types import SimpleNamespace

    from test_market_comparison import stores

    from kwb.eval import candle_comparison
    from kwb.forecast.baselines import decision_time

    day, station, series = date(2026, 10, 10), "KAUS", "KXHIGHAUS"
    cutoff = decision_time(day)
    original, frozen, _ = stores([day])
    calls = []

    def checked(name, expected, method):
        def accessor(value, *args):
            assert value == expected
            calls.append(name)
            return method(value, *args)

        return accessor

    source = SimpleNamespace(
        **{
            name: checked(name, series, getattr(original, name))
            for name in ("get_settlements", "get_observed_target_dates", "get_market_snapshots")
        }
    )
    predictions = SimpleNamespace(
        get_frozen_predictions=checked(
            "get_frozen_predictions", station, frozen.get_frozen_predictions
        )
    )
    outcomes = original.get_settlements(series, cutoff)
    for row in outcomes:
        row.open_time = cutoff - timedelta(days=1)
        row.event_ticker = "synthetic"
    candles = SimpleNamespace(
        get_event_candles=checked(
            "get_event_candles",
            series,
            lambda *args: [
                SimpleNamespace(
                    ticker=m.ticker,
                    yes_bid_dollars="0.10",
                    yes_ask_dollars="0.14",
                    end_period_at=cutoff - timedelta(minutes=1),
                    available_at=cutoff,
                )
                for m in outcomes
            ],
        )
    )
    collected = market_comparison.collected_comparison(
        source, predictions, [day], cutoff, frozenset(), station=station, series=series
    )
    history = candle_comparison.run_history(
        candles,
        source,
        predictions,
        dict(passed=True),
        dict(passed=True),
        run_time=cutoff,
        start=day,
        end=day,
        station=station,
        series=series,
    )
    assert collected["rows"][0]["model_brier"] == history["rows"][0]["model_brier"]
    assert all(
        name in calls
        for name in (
            "get_settlements",
            "get_frozen_predictions",
            "get_event_candles",
            "get_market_snapshots",
        )
    )


def test_nyc_never_enters_any_new_city_multiple_comparison_family():
    with pytest.raises(ValueError, match="new cities"):
        blend.secondary([], ["KNYC"], resamples=31)
    with pytest.raises(ValueError, match="new cities"):
        blend.adjust_model_market({"KNYC": dict(rows=[])}, ["KNYC"])
    panel = synthetic_panel()
    panel.append(dict(panel[-1], station="KNYC"))
    with pytest.raises(ValueError, match="KNYC"):
        blend.evaluate_blend(panel, 0.5, 0.1, resamples=31)


def test_secondary_weather_claims_require_both_contrasts_and_the_city_holm_adjustment(monkeypatch):
    def fitted(*args, **kwargs):
        return dict(
            evaluation=dict(
                weather_information=True,
                contrasts=dict(
                    blend_minus_market=dict(p_negative=0.01),
                    blend_minus_control=dict(p_negative=0.04),
                ),
            )
        )

    monkeypatch.setattr(blend, "experiment", fitted)
    stations = ["KAUS", "KDEN", "KMIA"]
    results = blend.secondary(synthetic_panel(), stations, resamples=31)
    assert all(r["conjunction_p"] == 0.04 for r in results.values())
    assert all(r["holm_p"] == pytest.approx(0.12) for r in results.values())
    assert not any(r["adjusted_weather_information"] for r in results.values())


def test_generalized_comparisons_reproduce_every_published_nyc_value_except_run_timestamps(
    tmp_path,
):
    import importlib.util
    from pathlib import Path

    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "state/phase3-cities/nyc-before").exists():
        pytest.skip("Local full frozen NYC oracle; generated defaults run in CI")
    spec = importlib.util.spec_from_file_location(
        "city_nyc_replay", "scripts/replay_phase3_cities_comparisons.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.replay(root, tmp_path)
