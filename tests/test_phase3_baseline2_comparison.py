"""Loader compatibility, score/verdict reuse, and fixed comparison cohorts."""

from datetime import UTC, date, datetime

import pytest

from kwb.eval import candle_comparison, market_comparison
from kwb.eval.baseline2_comparison import model_verdict, paired_brier
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import FittedHigh


@pytest.mark.parametrize(
    "differences,verdict",
    [
        ([-1.0] * 20, "Baseline 2 beats Baseline 1"),
        ([1.0] * 20, "Baseline 1 beats Baseline 2"),
        ([-1.0, 1.0] * 10, "not distinguishable"),
    ],
)
def test_model_comparisons_reuse_the_shared_interval_and_name_the_correct_baseline(
    differences, verdict
):
    original = market_comparison.bootstrap_difference(differences)
    translated = model_verdict(original)
    assert translated["verdict"] == verdict
    assert translated["mean_difference"] == original["mean_difference"]
    assert translated["interval_95"] == original["interval_95"]
    assert original["verdict"] in (
        "the model beats the market",
        "the market beats the model",
        "not distinguishable",
    )


def test_baseline_brier_comparisons_pair_only_common_days_and_preserve_daily_scores():
    two = [dict(day="2025-01-01", model_brier=0.1), dict(day="2025-01-02", model_brier=0.9)]
    one = [dict(day="2025-01-01", model_brier=0.2), dict(day="2025-01-03", model_brier=0.8)]
    result = paired_brier(two, one)
    assert result["rows"] == [dict(day="2025-01-01", baseline2_brier=0.1, baseline1_brier=0.2)]
    assert result["summary"]["days_scored"] == 1
    assert result["summary"]["mean_difference"] == -0.1


def test_comparison_loaders_default_to_the_existing_baseline_one_distribution():
    import inspect

    for method in (market_comparison.collected_comparison, candle_comparison.run_history):
        default = inspect.signature(method).parameters["distribution_loader"]
        assert default.kind is inspect.Parameter.KEYWORD_ONLY
        assert default.default == FittedHigh.from_dict


def test_a_failed_candle_gate_blocks_custom_distribution_loading_and_scoring():
    def loader(value):
        pytest.fail("A failed gate loaded a distribution")

    with pytest.raises(market_comparison.ComparisonStop, match="gate"):
        candle_comparison.run_history(
            None,
            None,
            None,
            {"passed": False},
            {"passed": True},
            run_time=datetime(2026, 12, 16, tzinfo=UTC),
            start=date(2024, 10, 24),
            end=date(2026, 12, 14),
            distribution_loader=loader,
        )


def test_both_existing_comparison_loops_use_the_custom_loader_without_changing_validity():
    from datetime import timedelta
    from types import SimpleNamespace

    from test_market_comparison import stores

    from kwb.forecast.baselines import decision_time

    day = date(2026, 10, 10)
    cutoff = decision_time(day)
    market, frozen, _ = stores([day])
    predictions = frozen.get_frozen_predictions("KNYC", cutoff)
    predictions[0]["distribution"] = {"different_format": True}
    calls = []
    distribution = IntegerNormalHigh(68, 2, 68, 0)

    def loader(payload):
        assert payload == {"different_format": True}
        calls.append(payload)
        return distribution

    settlements = market.get_settlements("KXHIGHNY", cutoff)
    for row in settlements:
        row.open_time = cutoff - timedelta(days=1)
        row.event_ticker = "synthetic"
    candles = SimpleNamespace(
        get_event_candles=lambda *args: [
            SimpleNamespace(
                ticker=row.ticker,
                yes_bid_dollars="0.10",
                yes_ask_dollars="0.14",
                end_period_at=cutoff - timedelta(minutes=1),
                available_at=cutoff,
            )
            for row in settlements
        ]
    )
    collected = market_comparison.collected_comparison(
        market, frozen, [day], cutoff, frozenset(), distribution_loader=loader
    )
    history = candle_comparison.run_history(
        candles,
        market,
        frozen,
        {"passed": True},
        {"passed": True},
        run_time=cutoff,
        start=day,
        end=day,
        distribution_loader=loader,
    )
    assert len(calls) == 2
    assert collected["ledger"] == history["ledger"] == []
    assert len(collected["rows"]) == len(history["rows"]) == 1
    assert collected["rows"][0]["model_probabilities"] == history["rows"][0]["model_probabilities"]
    assert collected["rows"][0]["model_brier"] == history["rows"][0]["model_brier"]


def test_comparison_reports_keep_collected_candles_and_the_precollection_subset_separate():
    from datetime import timedelta
    from types import SimpleNamespace

    from test_market_comparison import stores

    from kwb.eval.baseline1 import score_prediction
    from kwb.eval.baseline2_comparison import run_comparisons
    from kwb.forecast.baselines import decision_time

    days = [date(2026, 10, 6), date(2026, 10, 10)]
    now = decision_time(days[-1])
    market, old_predictions, _ = stores(days)
    settlements = market.get_settlements("KXHIGHNY", now)
    for row in settlements:
        row.open_time = decision_time(row.target_date) - timedelta(days=1)
        row.event_ticker = "synthetic"
    candles = SimpleNamespace(
        get_event_candles=lambda series, day, as_of: [
            SimpleNamespace(
                ticker=row.ticker,
                yes_bid_dollars="0.10",
                yes_ask_dollars="0.14",
                end_period_at=decision_time(day) - timedelta(minutes=1),
                available_at=decision_time(day),
            )
            for row in settlements
            if row.target_date == day
        ]
    )
    gate = {"passed": True}
    old_collected = market_comparison.collected_comparison(
        market, old_predictions, [days[-1]], now, frozenset()
    )
    old_history = candle_comparison.run_history(
        candles, market, old_predictions, gate, gate, run_time=now, start=days[0], end=days[-1]
    )
    dist = IntegerNormalHigh(68, 2, 68, 0)
    new_predictions = SimpleNamespace(
        get_frozen_predictions=lambda *args: [
            dict(
                station="KNYC",
                day=str(day),
                as_of=decision_time(day).isoformat(),
                distribution=dist.to_dict(),
                config_commit="generated",
            )
            for day in days
        ]
    )
    test_report = {
        "rows": [{**score_prediction(dist, 70, day), "observation": 70} for day in days],
        "ledger": [],
    }
    original_prediction = old_predictions.get_frozen_predictions("KNYC", now)[0]
    old_test_report = {
        "rows": [
            score_prediction(FittedHigh.from_dict(original_prediction["distribution"]), 70, days[0])
        ]
    }
    result = run_comparisons(
        new_predictions,
        old_predictions,
        market,
        candles,
        test_report,
        old_test_report,
        old_collected,
        old_history,
        gate,
        gate,
        now,
        frozenset(),
    )
    assert result["a_crps"]["summary"]["days_scored"] == 1
    assert result["a_crps"]["ledger"] == [
        {"day": str(days[1]), "reason": "no original Baseline 1 CLI score"}
    ]
    assert result["b_collected"]["summary"]["days_scored"] == 1
    assert result["c_candles"]["summary"]["days_scored"] == 2
    assert result["c_candles"]["before_collected_period"]["days_scored"] == 1
    assert result["d_brier"]["collected"]["summary"]["days_scored"] == 1
    assert result["d_brier"]["candles"]["summary"]["days_scored"] == 2
    assert result["d_brier"]["before_collected"]["summary"]["days_scored"] == 1
