"""Paired cohorts, quote validity and the predeclared bootstrap verdict."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from math import fsum
from random import Random
from statistics import fmean
from types import SimpleNamespace

import pytest

from kwb.eval.baseline1 import dates
from kwb.eval.market_comparison import (
    ComparisonStop,
    Quote,
    bootstrap_difference,
    collected_comparison,
    compare_day,
    percentile,
    preflight_settlements,
)
from kwb.forecast.baselines import FittedHigh, decision_time
from kwb.schemas import Bracket
from kwb.store import Store


def cohort(day=date(2026, 10, 10)):
    bounds = [(None, 65), (66, 67), (68, 69), (70, 71), (72, 73), (74, None)]
    bs = [Bracket(ticker=f"{day}-{i}", lower=a, upper=b) for i, (a, b) in enumerate(bounds)]
    cutoff = decision_time(day)
    qs = [
        Quote(
            b.ticker, "0.10", "0.14", cutoff - timedelta(minutes=1), cutoff - timedelta(minutes=1)
        )
        for b in bs
    ]
    dist = FittedHigh(70, ((70.0, 1),), 3.0, 70.0, 3.0, 30)
    return bs, qs, dist, cutoff


def test_model_and_market_scores_use_identical_days_brackets_and_decision_cutoffs():
    day = date(2026, 10, 10)
    bs, qs, dist, cutoff = cohort(day)
    row, reason = compare_day(
        day, dist, bs, qs, bs[3].ticker, as_of=cutoff, max_age=timedelta(minutes=5)
    )
    assert reason is None and row["day"] == str(day) and row["as_of"] == cutoff.isoformat()
    assert (
        set(row["model_probabilities"])
        == set(row["market_probabilities"])
        == {b.ticker for b in bs}
    )
    assert all(datetime.fromisoformat(q["available_at"]) <= cutoff for q in row["quotes"])
    qs[0] = replace(qs[0], available_at=cutoff + timedelta(microseconds=1))
    assert compare_day(
        day, dist, bs, qs, bs[3].ticker, as_of=cutoff, max_age=timedelta(minutes=5)
    ) == (None, "quote after decision time")


@pytest.mark.parametrize("invalid", ["missing", "stale", "zero_ask", "crossed", "wide"])
def test_any_invalid_bracket_quote_excludes_the_entire_day_with_a_reason(invalid):
    day = date(2026, 10, 10)
    bs, qs, dist, cutoff = cohort(day)
    if invalid == "missing":
        qs.pop()
    elif invalid == "stale":
        qs[0] = replace(qs[0], quote_at=cutoff - timedelta(minutes=5, microseconds=1))
    elif invalid == "zero_ask":
        qs[0] = replace(qs[0], ask="0", bid="0")
    elif invalid == "crossed":
        qs[0] = replace(qs[0], ask="0.09")
    else:
        qs[0] = replace(qs[0], ask="0.2001")
    row, reason = compare_day(
        day, dist, bs, qs, bs[3].ticker, as_of=cutoff, max_age=timedelta(minutes=5)
    )
    assert row is None and reason


def test_exact_quote_age_and_ten_cent_spread_boundaries_are_included():
    day = date(2026, 10, 10)
    bs, qs, dist, cutoff = cohort(day)
    qs[0] = replace(
        qs[0],
        quote_at=cutoff - timedelta(minutes=5),
        available_at=cutoff - timedelta(minutes=5),
        ask="0.20",
    )
    row, reason = compare_day(
        day, dist, bs, qs, bs[3].ticker, as_of=cutoff, max_age=timedelta(minutes=5)
    )
    assert row is not None and reason is None


def test_market_probabilities_sum_to_one_and_preserve_the_raw_midpoint_sum():
    day = date(2026, 10, 10)
    bs, qs, dist, cutoff = cohort(day)
    row, reason = compare_day(
        day, dist, bs, qs, bs[3].ticker, as_of=cutoff, max_age=timedelta(minutes=5)
    )
    assert reason is None
    assert row["raw_midpoint_sum_exact"] == "0.72"
    assert row["raw_midpoint_sum"] == pytest.approx(0.72)
    assert all(p == pytest.approx(1 / 6) for p in row["market_probabilities"].values())
    assert fsum(row["market_probabilities"].values()) == pytest.approx(1)


def stores(days, observed=None, missing_outcomes=()):
    settlements = []
    snapshots = {}
    predictions = []
    for day in days:
        bs, qs, dist, cutoff = cohort(day)
        predictions.append(
            {
                "station": "KNYC",
                "day": str(day),
                "as_of": cutoff.isoformat(),
                "distribution": dist.to_dict(),
                "config_commit": "synthetic",
            }
        )
        for i, b in enumerate(bs):
            common = dict(
                ticker=b.ticker,
                target_date=day,
                lower_bound_f=b.lower,
                upper_bound_f=b.upper,
                lower_inclusive=True,
                upper_inclusive=True,
                label_status="labeled",
                label="yes" if i == 3 else "no",
            )
            if day not in missing_outcomes:
                settlements.append(SimpleNamespace(**common))
            snapshots.setdefault(cutoff, []).append(
                SimpleNamespace(
                    **common,
                    yes_bid_dollars=qs[i].bid,
                    yes_ask_dollars=qs[i].ask,
                    available_at=qs[i].available_at,
                )
            )
    market = SimpleNamespace(
        get_settlements=lambda *a: settlements,
        get_observed_target_dates=lambda *a: list(days if observed is None else observed),
        get_market_snapshots=lambda s, t: snapshots.get(t, []),
    )
    frozen = SimpleNamespace(get_frozen_predictions=lambda *a: predictions)
    return market, frozen, snapshots


def test_the_known_collection_gap_is_ledgered_and_never_bridged():
    days = dates(date(2026, 10, 11), date(2026, 10, 29))
    observed = {days[0], days[1], days[-2], days[-1]}
    market, predictions, snapshots = stores(days, observed)
    snapshots[decision_time(date(2026, 10, 12))] = [
        SimpleNamespace(
            **{**r.__dict__, "available_at": datetime(2026, 10, 11, 15, 6, 50, tzinfo=UTC)}
        )
        for r in snapshots[decision_time(date(2026, 10, 12))]
    ]
    snapshots[decision_time(date(2026, 10, 28))] = []
    result = collected_comparison(
        market, predictions, days, datetime(2026, 12, 16, tzinfo=UTC), set()
    )
    assert {r["day"] for r in result["rows"]} == {"2026-10-11", "2026-10-29"}
    assert {r["day"] for r in result["ledger"]} == {str(d) for d in days[1:-1]}
    assert (
        next(r for r in result["ledger"] if r["day"] == "2026-10-12")["reason"]
        == "stale bracket quote"
    )


def test_every_target_date_is_either_scored_or_ledgered_exactly_once():
    days = dates(date(2026, 12, 10), date(2026, 12, 14))
    market, predictions, snapshots = stores(days, missing_outcomes={days[-1], days[-2]})
    snapshots[decision_time(days[1])] = []
    result = collected_comparison(
        market, predictions, days, datetime(2026, 12, 16, tzinfo=UTC), set()
    )
    scored = {r["day"] for r in result["rows"]}
    ledger = {r["day"] for r in result["ledger"]}
    assert scored.isdisjoint(ledger) and scored | ledger == {str(d) for d in days}
    assert len(result["rows"]) + len(result["ledger"]) == len(days)
    assert {r["day"] for r in result["ledger"] if r["reason"] == "not settled at run time"} == {
        str(d) for d in days[-2:]
    }


def test_earlier_quoted_dates_without_settlements_stop_before_scoring():
    day = date(2026, 12, 12)
    with pytest.raises(ComparisonStop):
        preflight_settlements([day], {day}, {}, set())
    preflight_settlements([day], {day}, {}, {"KXHIGHNY-26DEC12"})
    market, predictions, _ = stores([day], missing_outcomes={day})
    with pytest.raises(ComparisonStop):
        collected_comparison(market, predictions, [day], datetime(2026, 12, 16, tzinfo=UTC), set())


def test_frozen_prediction_reads_exclude_future_decision_cutoffs_and_detect_tampering(tmp_path):
    day = date(2026, 10, 10)
    _, _, dist, cutoff = cohort(day)
    payload = json.dumps(
        {
            "config_commit": "test",
            "predictions": [
                {
                    "station": "KNYC",
                    "day": str(day),
                    "as_of": cutoff.isoformat(),
                    "distribution": dist.to_dict(),
                    "config_commit": "test",
                }
            ],
        }
    ).encode()
    (tmp_path / "predictions.json").write_bytes(payload)
    (tmp_path / "frozen-manifest.json").write_text(
        json.dumps(
            {
                "config_commit": "test",
                "files": {"predictions.json": hashlib.sha256(payload).hexdigest()},
            }
        )
    )
    store = Store(tmp_path)
    assert store.get_frozen_predictions("KNYC", cutoff - timedelta(microseconds=1)) == []
    assert len(store.get_frozen_predictions("KNYC", cutoff)) == 1
    (tmp_path / "predictions.json").write_bytes(payload + b" ")
    with pytest.raises(ValueError, match="integrity"):
        store.get_frozen_predictions("KNYC", cutoff)


def test_the_circular_block_bootstrap_matches_an_independent_seeded_reference():
    values = [-1.0, 0.2, 0.5, 0.8, -0.1, 0.3, 1.2, 0.4, 0.6]
    rng = Random(20261215)
    expected = []
    for _ in range(100):
        starts = [rng.randrange(len(values)) for _ in range(2)]
        indices = [(s + i) % len(values) for s in starts for i in range(7)][: len(values)]
        expected.append(sum(values[i] for i in indices) / len(values))
    result = bootstrap_difference(values, resamples=100)
    assert result["mean_difference"] == pytest.approx(fmean(values))
    assert result["interval_95"] == pytest.approx(
        [percentile(expected, 0.025), percentile(expected, 0.975)]
    )
    assert percentile([0, 10], 0.025) == 0.25
    assert bootstrap_difference([-1, -2])["verdict"] == "the model beats the market"
    assert bootstrap_difference([1, 2])["verdict"] == "the market beats the model"
    assert bootstrap_difference([0, 0])["verdict"] == "not distinguishable"


def test_observed_target_dates_match_visible_history_at_microsecond_boundaries(tmp_path):
    from pathlib import Path

    from kwb.parse.kalshi import parse

    source = Path(__file__).parent / "fixtures/kalshi/2026-11-10T220044.749404Z.json.gz"
    store = Store(tmp_path / "store")
    parse([source], store)
    cutoff = datetime(2026, 11, 10, 22, 0, 44, 749404, tzinfo=UTC)
    for delta in (-1, 0, 1):
        moment = cutoff + timedelta(microseconds=delta)
        observed = store.get_observed_target_dates("KXHIGHLAX", moment)
        history = store.get_market_history("KXHIGHLAX", datetime(2026, 1, 1, tzinfo=UTC), moment)
        assert observed == sorted({r.target_date for r in history})
        assert bool(observed) == (delta >= 0)
